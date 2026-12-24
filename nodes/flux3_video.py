import io
import json

import numpy as np
import requests

from .base import REQUEST_TIMEOUT, SAFETY_TOLERANCE, BaseFlux

try:
    from comfy_api.input_impl import VideoFromFile
except ImportError:
    VideoFromFile = None
    print("[BFL] comfy_api.input_impl not found — Flux 3 Video nodes disabled (requires ComfyUI >= 0.3.30)")

VIDEO_DURATIONS = ["auto"] + [str(i) for i in range(5, 21)]
V2V_DURATIONS = ["auto"] + [str(i) for i in range(5, 16)]  # BFL caps v2v at 15 s (release 2026-08-17)
VIDEO_ASPECT_RATIOS = ["auto", "21:9", "2:1", "16:9", "4:3", "1:1", "3:4", "9:16", "9:21"]


class BaseFlux3Video(BaseFlux):
    CATEGORY = "BFL/Flux3"
    RETURN_TYPES = ("VIDEO",)
    RETURN_NAMES = ("video",)
    FUNCTION = "generate_video"
    URL_PATH = "flux-3-video"

    # Video generation outlasts the 40-attempt image ceiling; 5s interval -> ~20 min.
    # A real v2v+fhd task was still Generating at 11 min, so 120 attempts proved too low.
    VIDEO_MAX_ATTEMPTS = 240

    @classmethod
    def common_input_types(cls):
        return {
            "prompt": ("STRING", {"default": "", "multiline": True}),
            "resolution": (["hd", "fhd", "qhd", "uhd"], {"default": "hd"}),
            "duration": (VIDEO_DURATIONS, {"default": "auto"}),
            "aspect_ratio": (VIDEO_ASPECT_RATIOS, {"default": "auto"}),
            "generate_audio": ("BOOLEAN", {"default": True}),
            "safety_tolerance": SAFETY_TOLERANCE,
            "draft": ("BOOLEAN", {"default": False}),
        }

    def build_arguments(
        self, mode, prompt, resolution, duration, aspect_ratio, generate_audio, safety_tolerance, draft
    ):
        arguments = {"mode": mode, "prompt": prompt}
        if draft and resolution != "hd":
            # BFL rejects draft with any resolution other than hd; drafts always preview at hd
            print(f"[BFL] Warning: drafts always render at hd — ignoring resolution '{resolution}'")
            resolution = "hd"
        if resolution != "hd":
            arguments["resolution"] = resolution
        if duration != "auto":
            arguments["duration"] = int(duration)
        if aspect_ratio != "auto":
            arguments["aspect_ratio"] = aspect_ratio
        if not generate_audio:
            arguments["generate_audio"] = False
        if safety_tolerance != 2:
            arguments["safety_tolerance"] = safety_tolerance
        if draft:
            arguments["draft"] = True
        return arguments

    def process_result(self, result, output_format="jpeg"):
        try:
            sample_url = result["result"]["sample"]
            video_response = requests.get(sample_url, timeout=REQUEST_TIMEOUT)
            video_response.raise_for_status()
            size_mb = len(video_response.content) / (1024 * 1024)
            print(f"[BFL] Video downloaded ({size_mb:.1f} MB)")
            # A draft run returns a draft_cache URL: feed it to Flux 3 Video Draft Enhance for the full render
            if result["result"].get("draft_cache"):
                print(f"[BFL] Draft cache (for Flux 3 Video Draft Enhance): {result['result']['draft_cache']}")
            return (VideoFromFile(io.BytesIO(video_response.content)),)
        except KeyError as e:
            print(f"[BFL] KeyError: Missing expected key {e}")
            return self.create_blank_image()
        except Exception as e:
            print(f"[BFL] Error processing video result: {str(e)}")
            return self.create_blank_image()

    def create_blank_image(self):
        """Return a 1-frame black 512x512 VIDEO instead of an IMAGE tensor.

        Keeps the BaseFlux method name because every failure path in
        BaseFlux.get_result / post_request calls create_blank_image();
        a VIDEO-returning node must never emit an IMAGE tensor.
        """
        import av  # ships with ComfyUI; only needed on failure paths

        buffer = io.BytesIO()
        container = av.open(buffer, mode="w", format="mp4")
        stream = container.add_stream("h264", rate=1)
        stream.width = 512
        stream.height = 512
        stream.pix_fmt = "yuv420p"
        frame = av.VideoFrame.from_ndarray(np.zeros((512, 512, 3), dtype=np.uint8), format="rgb24")
        for packet in stream.encode(frame):
            container.mux(packet)
        for packet in stream.encode():
            container.mux(packet)
        container.close()
        buffer.seek(0)
        return (VideoFromFile(buffer),)

    def generate_video_request(self, arguments, config=None):
        try:
            task_id = self.post_request(self.URL_PATH, arguments, config)
            if task_id:
                print(f"Task ID '{task_id}'")
                return self.get_result(task_id, max_attempts=self.VIDEO_MAX_ATTEMPTS, config_override=config)
            return self.create_blank_image()
        except Exception as e:
            print(f"Error generating video: {str(e)}")
            return self.create_blank_image()


class Flux3VideoT2V(BaseFlux3Video):
    @classmethod
    def INPUT_TYPES(cls):
        return {"required": cls.common_input_types(), "optional": {"config": ("BFL_CONFIG",)}}

    def generate_video(
        self, prompt, resolution, duration, aspect_ratio, generate_audio, safety_tolerance, draft, config=None
    ):
        arguments = self.build_arguments(
            "t2v", prompt, resolution, duration, aspect_ratio, generate_audio, safety_tolerance, draft
        )
        return self.generate_video_request(arguments, config)


class Flux3Keyframes:
    """Combine up to 10 images into the keyframes string for Flux 3 Video I2V.

    Empty sockets are skipped. With timing "even" the connected images are sent
    as a plain list: the first starts the video, the last ends it, the middles
    fall evenly in between (per the BFL API, 3 or more need a set duration on
    the video node). With timing "custom" every image is sent as a
    [seconds, image] pair — the API allows no mixing, so all frames get a time:
    start_image is pinned at 0, each middle at its time widget, and end_image
    at end_time, which with duration "auto" also sets the clip length ("the
    video runs to the last pair's second, rounded up").
    """

    CATEGORY = "BFL/Flux3"
    RETURN_TYPES = ("STRING",)
    RETURN_NAMES = ("keyframes",)
    FUNCTION = "combine"

    MIDDLE_SLOTS = [(f"image_{i}", f"time_{i}") for i in range(2, 10)]

    @classmethod
    def INPUT_TYPES(cls):
        image_socket = ("STRING", {"forceInput": True, "tooltip": "Base64 image (from Image to Base64) or image URL"})
        time_widget = (
            "FLOAT",
            {
                "default": 0.0,
                "min": 0.0,
                "max": 20.0,
                "step": 0.05,
                "tooltip": 'Second to pin the matching image at — only used when timing is "custom"',
            },
        )
        optional = {"start_image": image_socket}
        for image_name, time_name in cls.MIDDLE_SLOTS:
            optional[image_name] = image_socket
            optional[time_name] = time_widget
        optional["end_image"] = image_socket
        optional["end_time"] = (
            "FLOAT",
            {
                "default": 5.0,
                "min": 0.0,
                "max": 20.0,
                "step": 0.05,
                "tooltip": 'Second the end image lands at (timing "custom") — with duration "auto" '
                "this is the clip length",
            },
        )
        return {
            "required": {
                "timing": (
                    ["even", "custom"],
                    {
                        "default": "even",
                        "tooltip": "even: images fall evenly across the clip; custom: start at 0, middles at "
                        "their time widgets, end at end_time",
                    },
                ),
            },
            "optional": optional,
        }

    def combine(self, timing="even", **inputs):
        frames = []
        if inputs.get("start_image"):
            frames.append([0.0, inputs["start_image"]])
        for image_name, time_name in self.MIDDLE_SLOTS:
            if inputs.get(image_name):
                frames.append([inputs.get(time_name, 0.0), inputs[image_name]])
        end_image = inputs.get("end_image")
        if end_image:
            frames.append([inputs.get("end_time", 0.0), end_image])
        if not frames:
            return ("",)
        if timing == "custom":
            frames.sort(key=lambda pair: pair[0])
            times = [pair[0] for pair in frames]
            if len(set(times)) != len(times):
                print(f"[BFL] Warning: duplicate keyframe times {times} — set a distinct time for each image")
            if end_image and frames[-1][1] is not end_image:
                print("[BFL] Warning: end_time is not the largest time — the end image will not end the video")
            return (json.dumps(frames),)
        return (json.dumps([image for _, image in frames]),)


class Flux3VideoI2V(BaseFlux3Video):
    @classmethod
    def INPUT_TYPES(cls):
        common = cls.common_input_types()
        return {
            "required": {
                "prompt": common.pop("prompt"),
                "keyframes": (
                    "STRING",
                    {
                        "default": "",
                        "multiline": True,
                        "tooltip": "Connect a Flux 3 Keyframes node, or paste a single image URL/base64, "
                        'or a JSON array of images or [seconds, image] pairs (up to 10): [[0, "..."], [4.5, "..."]]',
                    },
                ),
                **common,
            },
            "optional": {"config": ("BFL_CONFIG",)},
        }

    def generate_video(
        self,
        prompt,
        keyframes,
        resolution,
        duration,
        aspect_ratio,
        generate_audio,
        safety_tolerance,
        draft,
        config=None,
    ):
        arguments = self.build_arguments(
            "i2v", prompt, resolution, duration, aspect_ratio, generate_audio, safety_tolerance, draft
        )
        if not keyframes.strip():
            print("[BFL] i2v requires keyframes — connect a Flux 3 Keyframes node or an image string")
            return self.create_blank_image()
        try:
            arguments["keyframes"] = json.loads(keyframes)
        except ValueError:
            # Not JSON: treat as a single bare image (URL or base64) opening the clip, per the API docs
            arguments["keyframes"] = keyframes
        parsed = arguments["keyframes"]
        if (
            isinstance(parsed, list)
            and len(parsed) >= 3
            and all(isinstance(k, str) for k in parsed)
            and duration == "auto"
        ):
            print("[BFL] Warning: 3+ plain keyframes need a set duration — BFL rejects duration=auto for these")
        return self.generate_video_request(arguments, config)


class Flux3VideoV2V(BaseFlux3Video):
    @classmethod
    def INPUT_TYPES(cls):
        common = cls.common_input_types()
        common["duration"] = (V2V_DURATIONS, {"default": "auto"})
        return {
            "required": {"prompt": common.pop("prompt"), "start_video": ("STRING", {"default": ""}), **common},
            "optional": {"config": ("BFL_CONFIG",)},
        }

    def generate_video(
        self,
        prompt,
        start_video,
        resolution,
        duration,
        aspect_ratio,
        generate_audio,
        safety_tolerance,
        draft,
        config=None,
    ):
        arguments = self.build_arguments(
            "v2v", prompt, resolution, duration, aspect_ratio, generate_audio, safety_tolerance, draft
        )
        arguments["start_video"] = start_video
        return self.generate_video_request(arguments, config)


class Flux3VideoDraftEnhance(BaseFlux3Video):
    @classmethod
    def INPUT_TYPES(cls):
        return {
            "required": {
                "draft_cache": (
                    "STRING",
                    {
                        "default": "",
                        "tooltip": "The draft_cache URL a draft run printed to the console (valid until it "
                        "expires), or the base64 of the downloaded .bin bundle",
                    },
                ),
                "resolution": (
                    ["fhd", "qhd", "uhd", "hd"],
                    {"default": "fhd", "tooltip": "hd skips the upsampling pass; the generation itself is the same"},
                ),
                "safety_tolerance": SAFETY_TOLERANCE,
            },
            "optional": {"config": ("BFL_CONFIG",)},
        }

    def generate_video(self, draft_cache, resolution, safety_tolerance, config=None):
        if not draft_cache.strip():
            print("[BFL] Draft Enhance needs the draft_cache from a draft run (draft = true)")
            return self.create_blank_image()
        # The bundle pins prompt, seed and inputs of the draft, so resolution is the only choice left
        arguments = {"mode": "draft_enhance", "draft_cache": draft_cache.strip()}
        if resolution != "fhd":
            arguments["resolution"] = resolution
        if safety_tolerance != 2:
            arguments["safety_tolerance"] = safety_tolerance
        return self.generate_video_request(arguments, config)


class Flux31Video(BaseFlux3Video):
    """FLUX 3.1 Video: text-to-video, start-frame animation, and reference-to-video / video editing."""

    URL_PATH = "flux-3.1-video"
    MAX_REFERENCES = 8
    REFERENCE_SLOTS = [("image", 8), ("video", 4), ("audio", 4)]

    @classmethod
    def INPUT_TYPES(cls):
        converters = {"image": "Image to Base64", "video": "Video to Base64", "audio": "Audio to Base64"}
        references = {
            f"{kind}_{i}": (
                "STRING",
                {
                    "forceInput": True,
                    "tooltip": f"Reference {kind}: base64 from {converters[kind]}, or a URL. The prompt calls the "
                    f"connected ones {kind} 1, {kind} 2, ... in socket order. At most 8 references in total",
                },
            )
            for kind, count in cls.REFERENCE_SLOTS
            for i in range(1, count + 1)
        }
        return {
            "required": {
                "prompt": ("STRING", {"default": "", "multiline": True}),
                "mode": (["quality", "fast"], {"default": "quality"}),
                "resolution": (["hd", "fhd", "qhd", "uhd"], {"default": "hd"}),
                "duration": (VIDEO_DURATIONS, {"default": "auto"}),
                "aspect_ratio": (VIDEO_ASPECT_RATIOS, {"default": "auto"}),
                "safety_tolerance": SAFETY_TOLERANCE,
            },
            "optional": {
                "start_frame": (
                    "STRING",
                    {
                        "forceInput": True,
                        "tooltip": "Opening frame to animate (base64 or URL). Cannot be combined with references",
                    },
                ),
                **references,
                "webhook_url": ("STRING", {"default": ""}),
                "webhook_secret": ("STRING", {"default": ""}),
                "config": ("BFL_CONFIG",),
            },
        }

    def generate_video(
        self,
        prompt,
        mode,
        resolution,
        duration,
        aspect_ratio,
        safety_tolerance,
        start_frame=None,
        webhook_url="",
        webhook_secret="",
        config=None,
        **slots,
    ):
        references = []
        for kind, count in self.REFERENCE_SLOTS:
            names = [f"{kind}_{i}" for i in range(1, count + 1)]
            connected = [name for name in names if slots.get(name)]
            if connected != names[: len(connected)]:
                print(
                    f"[BFL] Warning: references {connected} skip a socket — BFL numbers them {kind} 1.."
                    f"{len(connected)} in this order, so '{kind} N' in the prompt shifts"
                )
            for name in connected:
                source = "url" if slots[name].startswith(("http://", "https://")) else "base64"
                references.append({"type": kind, source: slots[name]})
        if start_frame and references:
            print("[BFL] start_frame cannot be combined with references — not sending the request")
            return self.create_blank_image()
        if len(references) > self.MAX_REFERENCES:
            print(f"[BFL] {len(references)} references connected, BFL takes at most 8 — not sending the request")
            return self.create_blank_image()

        arguments = {"prompt": prompt}
        if start_frame:
            arguments["start_frame"] = start_frame
        if references:
            arguments["references"] = references
        if mode != "quality":
            arguments["mode"] = mode
        if resolution != "hd":
            arguments["resolution"] = resolution
        if duration != "auto":
            arguments["duration"] = int(duration)
        if aspect_ratio != "auto":
            arguments["aspect_ratio"] = aspect_ratio
        if safety_tolerance != 2:
            arguments["safety_tolerance"] = safety_tolerance
        if webhook_url:
            arguments["webhook_url"] = webhook_url
        if webhook_secret:
            arguments["webhook_secret"] = webhook_secret
        return self.generate_video_request(arguments, config)


class FluxVideoEdit(BaseFlux3Video):
    """FLUX Video Edit [fast] (flux-tools/video-edit-v1): transform a clip with an edit instruction.

    Duration, aspect ratio and audio follow the source, which is downscaled to 720p.
    The endpoint rejects every field beyond video, prompt and safety_tolerance (no seed,
    webhook or generation controls), so none are exposed.
    """

    URL_PATH = "flux-tools/video-edit-v1"

    @classmethod
    def INPUT_TYPES(cls):
        return {
            "required": {
                "prompt": (
                    "STRING",
                    {"default": "", "multiline": True, "tooltip": 'Edit instruction, e.g. "Remove the orange bucket."'},
                ),
                "video": (
                    "STRING",
                    {
                        "default": "",
                        "tooltip": "Clip to edit: MP4 URL or base64 (from Video to Base64). "
                        "Up to 15 s and 50 MiB, at least 160 px per side",
                    },
                ),
                "safety_tolerance": SAFETY_TOLERANCE,
            },
            "optional": {"config": ("BFL_CONFIG",)},
        }

    def generate_video(self, prompt, video, safety_tolerance, config=None):
        arguments = {"video": video, "prompt": prompt}
        if safety_tolerance != 2:
            arguments["safety_tolerance"] = safety_tolerance
        return self.generate_video_request(arguments, config)


class FluxVideoUpscale(BaseFlux3Video):
    """FLUX Video Upscale V2 (flux-tools/video-upscale-v2): 1x-5x super-resolution of a clip.

    The output keeps the source aspect ratio, audio track and frame rate (up to 30 fps).
    """

    URL_PATH = "flux-tools/video-upscale-v2"

    @classmethod
    def INPUT_TYPES(cls):
        return {
            "required": {
                "input_video": (
                    "STRING",
                    {
                        "default": "",
                        "tooltip": "Clip to upscale: MP4 URL or base64 (from Video to Base64). "
                        "Up to 60 s, 50 MB and 2560x1440",
                    },
                ),
                "upscale_factor": (
                    "FLOAT",
                    {
                        "default": 2.0,
                        "min": 1.0,
                        "max": 5.0,
                        "step": 0.1,
                        "tooltip": "Output scale relative to the source: 1-5 in creative mode, 1-3 in precise mode "
                        "(1 refines the clip at its own size). Frames are capped near 14 MP, "
                        "so large sources are upscaled by less than requested",
                    },
                ),
                "creativity": (
                    "INT",
                    {
                        "default": 1,
                        "min": 0,
                        "max": 1,
                        "tooltip": "0 = precise (source-faithful, for faces and products), "
                        "1 = creative detail enhancement",
                    },
                ),
                "safety_tolerance": SAFETY_TOLERANCE,
            },
            "optional": {
                "prompt": (
                    "STRING",
                    {
                        "default": "",
                        "multiline": True,
                        "tooltip": "Optional description of the clip's content, steering the enhanced detail",
                    },
                ),
                "webhook_url": ("STRING", {"default": ""}),
                "webhook_secret": ("STRING", {"default": ""}),
                "config": ("BFL_CONFIG",),
            },
        }

    def generate_video(
        self,
        input_video,
        upscale_factor,
        creativity,
        safety_tolerance,
        prompt="",
        webhook_url="",
        webhook_secret="",
        config=None,
    ):
        if creativity == 0 and upscale_factor > 3.0:
            print(f"[BFL] Warning: precise mode upscales up to 3x — sending 3 instead of {upscale_factor}")
            upscale_factor = 3.0
        arguments = {"input_video": input_video}
        if upscale_factor != 2.0:
            arguments["upscale_factor"] = upscale_factor
        if creativity != 1:
            arguments["creativity"] = creativity
        if safety_tolerance != 2:
            arguments["safety_tolerance"] = safety_tolerance
        if prompt and prompt.strip():
            arguments["prompt"] = prompt
        if webhook_url:
            arguments["webhook_url"] = webhook_url
        if webhook_secret:
            arguments["webhook_secret"] = webhook_secret
        return self.generate_video_request(arguments, config)


NODE_CLASS_MAPPINGS = (
    {
        "Flux3VideoT2V_BFL": Flux3VideoT2V,
        "Flux3VideoI2V_BFL": Flux3VideoI2V,
        "Flux3VideoV2V_BFL": Flux3VideoV2V,
        "Flux3VideoDraftEnhance_BFL": Flux3VideoDraftEnhance,
        "Flux3Keyframes_BFL": Flux3Keyframes,
        "Flux31Video_BFL": Flux31Video,
        "FluxVideoEdit_BFL": FluxVideoEdit,
        "FluxVideoUpscale_BFL": FluxVideoUpscale,
    }
    if VideoFromFile
    else {}
)

NODE_DISPLAY_NAME_MAPPINGS = (
    {
        "Flux3VideoT2V_BFL": "Flux 3 Video T2V (BFL)",
        "Flux3VideoI2V_BFL": "Flux 3 Video I2V (BFL)",
        "Flux3VideoV2V_BFL": "Flux 3 Video V2V (BFL)",
        "Flux3VideoDraftEnhance_BFL": "Flux 3 Video Draft Enhance (BFL)",
        "Flux3Keyframes_BFL": "Flux 3 Keyframes (BFL)",
        "Flux31Video_BFL": "Flux 3.1 Video (BFL)",
        "FluxVideoEdit_BFL": "Flux Video Edit (BFL)",
        "FluxVideoUpscale_BFL": "Flux Video Upscale (BFL)",
    }
    if VideoFromFile
    else {}
)
