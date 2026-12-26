"""Local files only. Called by the worker inside an ML Hub grant."""

import io
import json
import math
import subprocess
from pathlib import Path

import numpy as np
from PIL import Image, ImageOps


def normalized(x):
    return x / max(float(np.linalg.norm(x)), 1e-8)


def duration(path, *, track="video"):
    """Use the chosen stream clock. The container can include a longer audio tail."""
    out = subprocess.check_output(
        [
            "ffprobe",
            "-v",
            "error",
            "-show_entries",
            "format=duration:stream=codec_type,duration:stream_disposition=attached_pic",
            "-of",
            "json",
            str(path),
        ],
        timeout=30,
    )
    data = json.loads(out)
    streams = data["streams"]
    has_audio = any(s["codec_type"] == "audio" for s in streams)
    stream = next(
        (
            s
            for s in streams
            if s["codec_type"] == track and not s.get("disposition", {}).get("attached_pic")
        ),
        {},
    )
    for source in (stream, data.get("format", {})):
        try:
            seconds = float(source.get("duration"))
        except (TypeError, ValueError):
            continue
        if math.isfinite(seconds) and seconds > 0:
            return seconds, has_audio
    raise ValueError("No valid media duration")


def ffmpeg(path, start, options):
    return subprocess.check_output(
        [
            "ffmpeg",
            "-v",
            "error",
            "-nostdin",
            "-filter_threads",
            "2",
            "-threads",
            "2",
            "-ss",
            str(start),
            "-i",
            str(path),
            *options,
            "-threads",
            "2",
            "pipe:1",
        ],
        timeout=45,
    )


def frames(path, kind, check):
    if kind == "photo":
        with Image.open(path) as im:
            return [ImageOps.exif_transpose(im).convert("RGB")]
    seconds, _ = duration(path)
    n = 6 if kind == "animation" else 8
    images = []
    for i in range(n):
        check(0)
        raw = ffmpeg(
            path,
            max(0, seconds * i / n - 0.05),
            [
                "-map",
                "0:V:0",
                "-frames:v",
                "1",
                "-vf",
                "scale=512:512:force_original_aspect_ratio=decrease",
                "-f",
                "image2pipe",
                "-vcodec",
                "png",
            ],
        )
        if raw:
            images.append(Image.open(io.BytesIO(raw)).convert("RGB"))
    if not images:
        raise ValueError("No frames")
    return images


def motion_frames(path, start, n):
    raw = ffmpeg(
        path,
        start,
        [
            "-map",
            "0:V:0",
            "-an",
            "-frames:v",
            str(n),
            "-vf",
            "fps=15,scale=256:256:force_original_aspect_ratio=increase,crop=256:256",
            "-f",
            "rawvideo",
            "-pix_fmt",
            "rgb24",
        ],
    )
    if not raw:
        raise ValueError("No frames in motion clip")
    return raw


def cpu_encoder(name, path, threads=4):
    import onnxruntime as ort

    from .worker import PROFILES, file_hash

    if file_hash(path) != PROFILES[name]["version"]:
        raise ValueError("Unexpected encoder revision")
    opts = ort.SessionOptions()
    opts.intra_op_num_threads = threads
    opts.inter_op_num_threads = 1
    session = ort.InferenceSession(str(path), sess_options=opts, providers=["CPUExecutionProvider"])
    dino = name == "dino-cpu"
    mean = (0.485, 0.456, 0.406) if dino else (0.48145466, 0.4578275, 0.40821073)
    std = (0.229, 0.224, 0.225) if dino else (0.26862954, 0.26130258, 0.27577711)

    def encode(images):
        batch = []
        for im in images:
            w, h = im.size
            r = (256 if dino else 224) / min(w, h)
            if max(w, h) * r > 8192:
                raise ValueError("Extreme aspect ratio")
            im = im.resize((round(w * r), round(h * r)), Image.Resampling.BICUBIC)
            x = (im.width - 224) // 2
            y = (im.height - 224) // 2
            a = np.asarray(im.crop((x, y, x + 224, y + 224)), dtype="float32") / 255
            batch.append(((a - mean) / std).transpose(2, 0, 1))
        x = np.array(batch, dtype="float32")
        # Quantized exports may declare a fixed batch of one.
        if session.get_inputs()[0].shape[0] == 1 and len(x) > 1:
            v = np.concatenate([session.run(None, {"pixel_values": frame[None]})[0] for frame in x])
        else:
            v = session.run(None, {"pixel_values": x})[0]
        return v[:, 0] if v.ndim == 3 else v

    return encode


def torch_encoder(name, path, device, threads=4):
    import torch

    torch.set_num_threads(min(2, threads) if device == "cuda" else threads)
    if name.startswith("motion"):
        from torchvision.models import video

        gpu = device == "cuda"
        factory = video.swin3d_t if gpu else video.r2plus1d_18
        weights = video.Swin3D_T_Weights.DEFAULT if gpu else video.R2Plus1D_18_Weights.DEFAULT
        model = factory(weights=None)
        model.load_state_dict(torch.load(path, weights_only=True, map_location="cpu"))
        if gpu:
            model.head = torch.nn.Identity()
        else:
            model.fc = torch.nn.Identity()
        model.eval().to(device)
        n = 32 if gpu else 16

        def encode(file, kind, check):
            seconds, _ = duration(file)
            outputs = []
            for position in [0, 0.5, 1]:
                check(0)
                raw = motion_frames(file, position * max(0, seconds - n / 15), n)
                x = (
                    torch.frombuffer(bytearray(raw), dtype=torch.uint8)
                    .reshape(-1, 256, 256, 3)
                    .permute(0, 3, 1, 2)
                )
                x = x[torch.arange(n).clamp_max(len(x) - 1)]
                outputs.append(model(weights.transforms()(x)[None].to(device))[0].cpu().numpy())
            return np.concatenate(outputs)

        return encode
    if name == "audio-gpu":
        from transformers import ClapFeatureExtractor, ClapModel

        model = (
            ClapModel.from_pretrained(path, local_files_only=True, weights_only=True)
            .eval()
            .to(device)
        )
        processor = ClapFeatureExtractor.from_pretrained(path, local_files_only=True)

        def encode(file, kind, check):
            seconds, has_audio = duration(file, track="audio")
            if not has_audio:
                return np.zeros(model.config.projection_dim)
            raw = ffmpeg(
                file,
                max(0, (seconds - 10) / 2),
                ["-map", "0:a:0", "-vn", "-ac", "1", "-ar", "48000", "-t", "10", "-f", "f32le"],
            )
            inputs = processor(
                np.frombuffer(raw, dtype="<f4"), sampling_rate=48000, return_tensors="pt"
            ).to(device)
            y = model.get_audio_features(**inputs)
            return getattr(y, "pooler_output", y)[0].cpu().numpy()

        return encode
    from transformers import AutoImageProcessor, AutoModel

    processor = AutoImageProcessor.from_pretrained(path, local_files_only=True)
    model = (
        AutoModel.from_pretrained(path, local_files_only=True, use_safetensors=True)
        .eval()
        .to(device)
    )

    def encode(file, kind, check):
        x = processor(images=frames(file, kind, check), return_tensors="pt").to(device)
        v = (
            model.get_image_features(**x)
            if name == "siglip-gpu"
            else model(**x).last_hidden_state[:, 0]
        )
        return getattr(v, "pooler_output", v).mean(0).cpu().numpy()

    return encode


def extract(rep, name, keys, items, check):
    path = Path(rep.cfg["weights"][name])
    if name in ["clip-cpu", "dino-cpu"]:
        encoder = cpu_encoder(name, path, getattr(check, "threads", 4))
        for k in keys:
            images = frames(rep.root / k, items[k]["kind"], check)
            yield normalized(encoder(images).mean(0))
    else:
        import torch

        device = "cuda" if name.endswith("-gpu") else "cpu"
        try:
            with torch.inference_mode():
                encoder = torch_encoder(name, path, device, getattr(check, "threads", 4))
                for k in keys:
                    yield normalized(encoder(rep.root / k, items[k]["kind"], check))
                del encoder
        finally:
            if device == "cuda":
                torch.cuda.empty_cache()
