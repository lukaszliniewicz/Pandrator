"""Manager-owned presentation catalogue for setup and component management.

This module intentionally contains no Qt imports and no installation behavior.
The same typed metadata can be projected by the recovery UI, the Pandrator
WebUI, the CLI, and future native clients.
"""

from __future__ import annotations

from dataclasses import dataclass, replace

from ..measurements import for_model as measured_figures
from ..models import (
    ComponentCapability,
    ComponentInstallOption,
    ComponentModel,
    ComponentOptionChoice,
    ComponentSection,
    SizeProvenance,
)
from .text_recognition import model_bytes as text_recognition_model_bytes
from .text_recognition import package_sizes

MiB = 1024**2
GiB = 1024**3


def capability(
    capability_id: str,
    label: str,
    *,
    available: bool = True,
    description: str = "",
) -> ComponentCapability:
    return ComponentCapability(
        id=capability_id,
        label=label,
        available=available,
        description=description,
    )


def model(
    model_id: str,
    label: str,
    *,
    description: str = "",
    license_name: str | None = None,
    license_url: str | None = None,
    usage_note: str = "",
    capabilities: tuple[str, ...] = (),
    estimated_download_bytes: int | None = None,
) -> ComponentModel:
    return ComponentModel(
        id=model_id,
        label=label,
        description=description,
        license_name=license_name,
        license_url=license_url,
        usage_note=usage_note,
        capabilities=capabilities,
        estimated_download_bytes=estimated_download_bytes,
        size_provenance=SizeProvenance.ESTIMATE,
    )


def choice(
    value: str,
    label: str,
    description: str = "",
    *,
    requires: dict[str, tuple[str, ...]] | None = None,
) -> ComponentOptionChoice:
    return ComponentOptionChoice(
        value=value,
        label=label,
        description=description,
        requires=requires or {},
    )


@dataclass(frozen=True, slots=True)
class ComponentPresentation:
    section: ComponentSection
    order: int
    summary: str
    guidance: str
    languages: tuple[str, ...] = ()
    capabilities: tuple[ComponentCapability, ...] = ()
    models: tuple[ComponentModel, ...] = ()
    install_options: tuple[ComponentInstallOption, ...] = ()
    estimated_download_bytes: int | None = None
    estimated_installed_bytes: int | None = None
    size_provenance: SizeProvenance = SizeProvenance.ESTIMATE
    size_note: str = (
        "Approximate requirement; the exact transfer depends on platform, "
        "compute variant, caches, and selected models."
    )


COMMERCIAL_APACHE = "Commercial use is permitted under the Apache-2.0 terms."
COMMERCIAL_MIT = "Commercial use is permitted under the MIT terms."


PRESENTATIONS: dict[str, ComponentPresentation] = {
    "pandrator": ComponentPresentation(
        section=ComponentSection.CORE,
        order=0,
        summary="The Pandrator browser application and background worker.",
        guidance=(
            "Install this first. It provides the workspace used to create "
            "audiobooks, voiceovers, subtitles, and dubbing projects. Speech "
            "engines are optional and can be added now or later."
        ),
        capabilities=(
            capability("web_workspace", "Browser workspace"),
            capability("durable_jobs", "Background jobs"),
            capability("recovery", "Manager-backed recovery"),
        ),
        estimated_download_bytes=650 * MiB,
        estimated_installed_bytes=3 * GiB,
        size_note=(
            "Estimate includes Pandrator's private Python runtime. Project "
            "files and generated media are stored separately."
        ),
    ),
    "audio_cpp": ComponentPresentation(
        section=ComponentSection.TEXT_TO_SPEECH,
        order=5,
        summary=(
            "One local speech provider with multiple models to choose from, "
            "including Qwen3 TTS, Fish Audio S2 Pro, VoxCPM2, and more."
        ),
        guidance=(
            "Select the model packages you want to download below. Then choose "
            "an installed model in Pandrator's Generate audio settings; you can "
            "switch models there or add more packages later. CustomVoice, "
            "Kokoro and Magpie offer ready-made voices; Kokoro is quick "
            "without a graphics card. VoiceDesign creates a voice from a "
            "description. Base and cloning models need a "
            "voice reference recording. Leave the compute choice on Automatic "
            "unless you need a specific backend. CPU, Vulkan, and CUDA are "
            "available on Windows and Linux x86_64."
        ),
        languages=("Language and voice coverage depend on the selected model package.",),
        capabilities=(
            capability("voice_design", "Voice design"),
            capability("voice_cloning", "Voice cloning"),
            capability("prebuilt_voices", "Pre-built voices"),
            capability("multilingual", "Multilingual"),
            capability("native_runtime", "Native runtime"),
        ),
        models=(
            model(
                "qwen3_tts_1_7b_base_q8_0",
                "Qwen3 TTS 1.7B Base Q8_0",
                description="Reference-audio cloning with the default Q8_0 GGUF package.",
                license_name="Apache-2.0",
                license_url="https://huggingface.co/Qwen/Qwen3-TTS-12Hz-1.7B-Base",
                usage_note=COMMERCIAL_APACHE,
                capabilities=("voice_cloning",),
                estimated_download_bytes=2_695_175_104,
            ),
            model(
                "qwen3_tts_1_7b_customvoice_q8_0",
                "Qwen3 TTS 1.7B CustomVoice Q8_0",
                description="Named built-in speakers without a reference recording.",
                license_name="Apache-2.0",
                license_url="https://huggingface.co/Qwen/Qwen3-TTS-12Hz-1.7B-CustomVoice",
                usage_note=COMMERCIAL_APACHE,
                capabilities=("prebuilt_voices",),
                estimated_download_bytes=2_817_044_064,
            ),
            model(
                "qwen3_tts_1_7b_voicedesign_q8_0",
                "Qwen3 TTS 1.7B VoiceDesign Q8_0",
                description="Describe a new voice in words; no reference recording is needed. Supports ten languages.",
                license_name="Apache-2.0",
                license_url="https://huggingface.co/Qwen/Qwen3-TTS-12Hz-1.7B-VoiceDesign",
                usage_note=COMMERCIAL_APACHE,
                capabilities=("voice_design", "multilingual"),
                estimated_download_bytes=2_816_988_960,
            ),
            model(
                "fish_audio_s2_pro_q8_0",
                "Fish Audio S2 Pro Q8_0",
                description="Expressive multilingual synthesis and reference-audio cloning.",
                license_name="Fish Audio Research License",
                license_url="https://huggingface.co/rodrigomt/s2-pro-gguf/blob/main/LICENSE.md",
                usage_note=(
                    "Research and non-commercial use; commercial use requires a "
                    "separate Fish Audio licence."
                ),
                capabilities=("voice_cloning", "multilingual"),
                estimated_download_bytes=6_317_911_232,
            ),
            model(
                "voxcpm2_q8_0",
                "VoxCPM2 Q8_0",
                description="High-fidelity multilingual speech with a reference voice.",
                license_name="Apache-2.0",
                license_url="https://huggingface.co/openbmb/VoxCPM2",
                usage_note=COMMERCIAL_APACHE,
                capabilities=("voice_cloning", "multilingual"),
                estimated_download_bytes=2_955_000_480,
            ),
            model(
                "magpie_tts_q8_0",
                "MagpieTTS Multilingual 357M Q8_0",
                description="Five pre-built speakers across nine supported languages.",
                license_name="NVIDIA Open Model License",
                license_url="https://huggingface.co/nvidia/magpie_tts_multilingual_357m",
                usage_note=(
                    "Review NVIDIA's model terms and the model card before commercial distribution."
                ),
                capabilities=("prebuilt_voices", "multilingual"),
                estimated_download_bytes=1_562_142_912,
            ),
            model(
                "chatterbox_q8_0",
                "Chatterbox Q8_0",
                description="Expressive multilingual synthesis from a reference recording.",
                license_name="MIT",
                license_url="https://huggingface.co/ResembleAI/chatterbox",
                usage_note=COMMERCIAL_MIT,
                capabilities=("voice_cloning", "multilingual"),
                estimated_download_bytes=2_088_393_668,
            ),
            model(
                "omnivoice_q8_0",
                "OmniVoice Q8_0",
                description="Massively multilingual cloning and voice design.",
                license_name="See model card",
                license_url="https://huggingface.co/k2-fsa/OmniVoice",
                usage_note="Review the authoritative model card before use or redistribution.",
                capabilities=("voice_cloning", "multilingual"),
                estimated_download_bytes=1_350_288_416,
            ),
            model(
                "pocket_tts_english_q8_0",
                "PocketTTS English Q8_0",
                description="Small CPU-friendly English TTS and voice-cloning package.",
                license_name="See model card",
                license_url="https://huggingface.co/kyutai/pocket-tts",
                usage_note="Review the model card's licence and gated-use conditions.",
                capabilities=("voice_cloning", "prebuilt_voices"),
                estimated_download_bytes=134_051_128,
            ),
            model(
                "fireredtts3_base_q8_0",
                "FireRedTTS3 Base Q8_0 (experimental)",
                description="Experimental multilingual reference-audio cloning package.",
                license_name="See model card",
                license_url="https://huggingface.co/FireRedTeam/FireRedTTS3",
                usage_note="Experimental selection; review the authoritative model card before use.",
                capabilities=("voice_cloning", "multilingual"),
                estimated_download_bytes=4_180_334_848,
            ),
            model(
                "breeze_tts_2_q8_0",
                "BreezeTTS 2 Q8_0",
                description=(
                    "Instruction-conditioned English and Mandarin voice design "
                    "with optional reference-audio cloning."
                ),
                license_name="BreezeBlue Research and Non-Commercial License 1.1",
                license_url=(
                    "https://huggingface.co/audio-cpp/audio.cpp-gguf/blob/"
                    "dc6fecccc2b0c6bdda0a8b2f38fa61394fee0b9c/"
                    "Breeze-TTS-2-GGUF/LICENSE"
                ),
                usage_note=(
                    "Research and non-commercial use only; commercial use "
                    "requires a separate written licence."
                ),
                capabilities=("voice_design", "voice_cloning", "multilingual"),
                estimated_download_bytes=5_079_668_352,
            ),
        ),
        install_options=(
            ComponentInstallOption(
                key="drama3_memory",
                label="Drama 3 memory use",
                description=(
                    "Disk-backed experts use a small cache instead of keeping all expert "
                    "weights resident. Generation is slower; the remaining model still "
                    "needs enough memory. This does not guarantee an 8 GiB GPU will fit."
                ),
                default="native",
                choices=(
                    choice("native", "Native defaults"),
                    choice("disk", "Disk-backed experts (lower memory)"),
                ),
            ),
            ComponentInstallOption(
                key="kokoro_japanese",
                label="Kokoro Japanese support",
                description=(
                    "For Kokoro packages: adds native MeCab and the UniDic "
                    "pronunciation dictionary for Japanese voices. About 502 MiB "
                    "extra download; allow 3 GiB extra disk space for one Kokoro "
                    "precision, including cache and temporary files. Pandrator "
                    "manages these dependencies privately; no system setup is needed."
                ),
                default="disabled",
                choices=(
                    choice("disabled", "Not installed (smaller download)"),
                    choice("enabled", "Add Japanese support"),
                ),
            ),
        ),
        # The program itself; each model states its own size.
        estimated_download_bytes=1 * GiB,
        estimated_installed_bytes=1 * GiB,
        size_note=(
            "The program that runs the models, without any model. Every model states its own size."
        ),
    ),
    "kokoro": ComponentPresentation(
        section=ComponentSection.TEXT_TO_SPEECH,
        order=10,
        summary=("Fast, lightweight local speech with a generous built-in voice catalogue."),
        guidance=(
            "For a new installation, choose the Kokoro package of audio.cpp "
            "instead: the same voices in a much smaller download, on more "
            "graphics cards. This separate engine stays for projects that use "
            "it, and its English follows the original model's own dictionary."
        ),
        languages=(
            "English (US)",
            "English (UK)",
            "Spanish",
            "French",
            "Hindi",
            "Italian",
            "Japanese",
            "Brazilian Portuguese",
            "Mandarin Chinese",
        ),
        capabilities=(
            capability("voice_cloning", "Voice cloning", available=False),
            capability("prebuilt_voices", "Pre-built voices"),
            capability("cpu_friendly", "CPU-friendly"),
        ),
        models=(
            model(
                "kokoro-82m-v1",
                "Kokoro-82M v1.0",
                license_name="Apache-2.0",
                license_url="https://huggingface.co/hexgrad/Kokoro-82M",
                usage_note=COMMERCIAL_APACHE,
                capabilities=("prebuilt_voices",),
                estimated_download_bytes=350 * MiB,
            ),
        ),
        # Measured on Windows: 5.2 GB in its folder, 1 GB of pip's downloads and
        # 0.35 GB for the model.
        estimated_download_bytes=1536 * MiB,
        estimated_installed_bytes=6656 * MiB,
        size_note=(
            "Estimate from an installation measured on Windows, for the "
            "processor. It includes Kokoro's own Python packages and the model."
        ),
    ),
    "qwen_tts": ComponentPresentation(
        section=ComponentSection.TEXT_TO_SPEECH,
        order=20,
        summary=(
            "Flexible local speech with both reference-audio cloning and named built-in speakers."
        ),
        guidance=(
            "Choose which family is prepared when the service starts. The "
            "other family downloads automatically when it is first selected "
            "in Pandrator. The 1.7B model is recommended; 0.6B Base remains "
            "available for constrained systems."
        ),
        languages=(
            "Chinese",
            "English",
            "Japanese",
            "Korean",
            "German",
            "French",
            "Russian",
            "Portuguese",
            "Spanish",
            "Italian",
        ),
        capabilities=(
            capability("voice_cloning", "Voice cloning"),
            capability("prebuilt_voices", "Pre-built voices"),
            capability("multilingual", "Multilingual"),
        ),
        models=(
            model(
                "qwen3-tts-0.6b-base",
                "Qwen3-TTS 0.6B Base",
                description="Small Base model for reference-audio cloning.",
                license_name="Apache-2.0",
                license_url="https://huggingface.co/Qwen/Qwen3-TTS-12Hz-0.6B-Base",
                usage_note=COMMERCIAL_APACHE,
                capabilities=("voice_cloning",),
                estimated_download_bytes=2 * GiB,
            ),
            model(
                "qwen3-tts-1.7b-base",
                "Qwen3-TTS 1.7B Base",
                description="Higher-capacity Base model for voice cloning.",
                license_name="Apache-2.0",
                license_url="https://huggingface.co/Qwen/Qwen3-TTS-12Hz-1.7B-Base",
                usage_note=COMMERCIAL_APACHE,
                capabilities=("voice_cloning",),
                estimated_download_bytes=4 * GiB,
            ),
            model(
                "qwen3-tts-1.7b-customvoice",
                "Qwen3-TTS 1.7B CustomVoice",
                description="Named built-in speakers; no reference audio required.",
                license_name="Apache-2.0",
                license_url="https://huggingface.co/Qwen/Qwen3-TTS-12Hz-1.7B-CustomVoice",
                usage_note=COMMERCIAL_APACHE,
                capabilities=("prebuilt_voices",),
                estimated_download_bytes=4 * GiB,
            ),
        ),
        install_options=(
            ComponentInstallOption(
                key="initial_model",
                label="Voice mode",
                description="Which Qwen model family should be prepared first.",
                default="base",
                choices=(
                    choice("base", "Base · clone a reference voice"),
                    choice("customvoice", "CustomVoice · named speakers"),
                ),
            ),
            ComponentInstallOption(
                key="model_size",
                label="Model size",
                description="Larger models need more memory and disk space.",
                default="1.7b",
                choices=(
                    choice(
                        "0.6b",
                        "0.6B · smaller",
                        requires={"initial_model": ("base",)},
                    ),
                    choice("1.7b", "1.7B · higher capacity"),
                ),
            ),
            ComponentInstallOption(
                key="quantization",
                label="Model precision",
                description="Q8_0 is smaller; FP16 preserves full precision.",
                state_field="quantization",
                default="q8_0",
                choices=(
                    choice("q8_0", "Q8_0 · smaller download"),
                    choice("f16", "FP16 · full precision"),
                ),
            ),
        ),
        estimated_download_bytes=4 * GiB,
        estimated_installed_bytes=8 * GiB,
    ),
    "xtts": ComponentPresentation(
        section=ComponentSection.TEXT_TO_SPEECH,
        order=30,
        summary=("Mature multilingual speech generation from short reference recordings."),
        guidance=(
            "Choose XTTS when cross-language voice cloning is the priority. "
            "CUDA is considerably faster; CPU mode remains available."
        ),
        languages=(
            "English",
            "Spanish",
            "French",
            "German",
            "Italian",
            "Portuguese",
            "Polish",
            "Turkish",
            "Russian",
            "Dutch",
            "Czech",
            "Arabic",
            "Chinese",
            "Japanese",
            "Hungarian",
            "Korean",
        ),
        capabilities=(
            capability("voice_cloning", "Voice cloning"),
            capability("prebuilt_voices", "Pre-built voices", available=False),
            capability("cross_language", "Cross-language cloning"),
        ),
        models=(
            model(
                "xtts-v2",
                "XTTS v2",
                license_name="Coqui Public Model License 1.0.0",
                license_url="https://huggingface.co/coqui/XTTS-v2/blob/main/LICENSE.txt",
                usage_note="The model and its outputs are licensed for non-commercial use only.",
                capabilities=("voice_cloning", "cross_language"),
                estimated_download_bytes=2 * GiB,
            ),
        ),
        estimated_download_bytes=3 * GiB,
        estimated_installed_bytes=7 * GiB,
    ),
    "voxcpm": ComponentPresentation(
        section=ComponentSection.TEXT_TO_SPEECH,
        order=40,
        summary=("High-fidelity multilingual speech conditioned by an uploaded reference voice."),
        guidance=(
            "A comparatively large model. CUDA is strongly recommended for "
            "normal use; CPU mode is available for compatibility and testing "
            "but generation will be much slower. Its model is downloaded into "
            "the shared Pandrator data directory the first time the service starts."
        ),
        languages=(
            "Arabic",
            "Chinese",
            "English",
            "French",
            "German",
            "Hindi",
            "Italian",
            "Japanese",
            "Korean",
            "Polish",
            "Portuguese",
            "Russian",
            "Spanish",
            "Turkish",
            "Vietnamese",
        ),
        capabilities=(
            capability("voice_cloning", "Voice cloning"),
            capability("prebuilt_voices", "Pre-built voices", available=False),
            capability("cuda_recommended", "CUDA recommended"),
        ),
        models=(
            model(
                "voxcpm2",
                "VoxCPM2 (BF16)",
                license_name="Apache-2.0",
                license_url="https://huggingface.co/openbmb/VoxCPM2",
                usage_note=COMMERCIAL_APACHE,
                capabilities=("voice_cloning",),
                estimated_download_bytes=9 * GiB,
            ),
        ),
        estimated_download_bytes=10 * GiB,
        estimated_installed_bytes=18 * GiB,
    ),
    "fish_speech": ComponentPresentation(
        section=ComponentSection.TEXT_TO_SPEECH,
        order=50,
        summary=(
            "Expressive, broad-language synthesis and rapid cloning through "
            "the native Fish S2 runtime."
        ),
        guidance=(
            "Japanese, English, and Chinese have the strongest support. "
            "Quantization trades model size against quality."
        ),
        languages=(
            "Japanese",
            "English",
            "Chinese",
            "Korean",
            "Spanish",
            "Portuguese",
            "Arabic",
            "Russian",
            "French",
            "German",
            "Polish",
            "Italian",
            "Turkish",
            "Hindi",
            "Ukrainian",
        ),
        capabilities=(
            capability("voice_cloning", "Voice cloning"),
            capability("prebuilt_voices", "Pre-built voices", available=False),
            capability("multilingual", "Broad language coverage"),
        ),
        models=(
            model(
                "fish-s2-pro-gguf",
                "Fish Audio S2 Pro GGUF",
                license_name="Fish Audio Research License",
                license_url="https://huggingface.co/rodrigomt/s2-pro-gguf/blob/main/LICENSE.md",
                usage_note=(
                    "Research and non-commercial use; commercial use requires "
                    "a separate Fish Audio licence."
                ),
                capabilities=("voice_cloning",),
                estimated_download_bytes=4 * GiB,
            ),
        ),
        install_options=(
            ComponentInstallOption(
                key="quantization",
                label="Model quantization",
                state_field="quantization",
                description="Smaller quantizations use less memory and disk.",
                default="q6_k",
                choices=tuple(
                    choice(value, label)
                    for value, label in (
                        ("f16", "F16 · largest"),
                        ("q8_0", "Q8_0"),
                        ("q6_k", "Q6_K · recommended"),
                        ("q5_k_m", "Q5_K_M"),
                        ("q4_k_m", "Q4_K_M"),
                        ("q3_k", "Q3_K"),
                        ("q2_k", "Q2_K · smallest"),
                    )
                ),
            ),
        ),
        estimated_download_bytes=5 * GiB,
        estimated_installed_bytes=9 * GiB,
    ),
    "voxtral": ComponentPresentation(
        section=ComponentSection.TEXT_TO_SPEECH,
        order=60,
        summary="GPU speech generation with a curated catalogue of preset voices.",
        guidance=(
            "Uses preset speakers and a WGPU-compatible accelerator on Windows "
            "and Linux. There is no supported CPU-only path."
        ),
        languages=(
            "Arabic",
            "English",
            "German",
            "Spanish",
            "French",
            "Hindi",
            "Italian",
            "Dutch",
            "Portuguese",
        ),
        capabilities=(
            capability("voice_cloning", "Voice cloning", available=False),
            capability("prebuilt_voices", "Pre-built voices"),
            capability("gpu_required", "GPU required"),
        ),
        models=(
            model(
                "voxtral-4b-tts-2603",
                "Voxtral 4B TTS 2603 (BF16)",
                license_name="CC BY-NC 4.0",
                license_url="https://huggingface.co/mistralai/Voxtral-4B-TTS-2603",
                usage_note="Non-commercial use only under the stated terms.",
                capabilities=("prebuilt_voices",),
                estimated_download_bytes=9 * GiB,
            ),
        ),
        estimated_download_bytes=10 * GiB,
        estimated_installed_bytes=16 * GiB,
    ),
    "silero": ComponentPresentation(
        section=ComponentSection.TEXT_TO_SPEECH,
        order=70,
        summary=("Fast, CPU-friendly speech with modern East European and regional voices."),
        guidance=(
            "A strong lightweight choice for CPU systems. Pandrator exposes "
            "verified official voice packs; some packs have non-commercial terms."
        ),
        languages=(
            "Armenian",
            "Azerbaijani",
            "Belarusian",
            "English",
            "Spanish",
            "French",
            "Georgian",
            "German",
            "Kazakh",
            "Russian",
            "Ukrainian",
            "Uzbek",
        ),
        capabilities=(
            capability("voice_cloning", "Voice cloning", available=False),
            capability("prebuilt_voices", "Pre-built voices"),
            capability("cpu_friendly", "CPU-friendly"),
        ),
        models=(
            model(
                "silero-official-packs",
                "Official Silero voice packs",
                description="Commercial MIT and non-commercial CC variants are available.",
                license_name="MIT / CC BY-NC-SA 4.0",
                license_url="https://github.com/snakers4/silero-models",
                usage_note="Usage depends on the selected official voice pack.",
                capabilities=("prebuilt_voices",),
                estimated_download_bytes=250 * MiB,
            ),
        ),
        estimated_download_bytes=500 * MiB,
        estimated_installed_bytes=1 * GiB,
    ),
    "chatterbox": ComponentPresentation(
        section=ComponentSection.TEXT_TO_SPEECH,
        order=80,
        summary=("Expressive, cross-language speech generated from a reference recording."),
        guidance=(
            "CUDA is recommended for interactive generation. CPU works but is substantially slower."
        ),
        languages=(
            "Arabic",
            "Danish",
            "German",
            "Greek",
            "English",
            "Spanish",
            "Finnish",
            "French",
            "Hebrew",
            "Hindi",
            "Italian",
            "Japanese",
            "Korean",
            "Malay",
            "Dutch",
            "Norwegian",
            "Polish",
            "Portuguese",
            "Russian",
            "Swedish",
            "Swahili",
            "Turkish",
            "Chinese",
        ),
        capabilities=(
            capability("voice_cloning", "Voice cloning"),
            capability("prebuilt_voices", "Pre-built voices", available=False),
            capability("expressive", "Expressive speech"),
        ),
        models=(
            model(
                "chatterbox-turbo",
                "Chatterbox Turbo (English, 350M)",
                license_name="MIT",
                license_url="https://huggingface.co/ResembleAI/chatterbox-turbo",
                usage_note=COMMERCIAL_MIT,
                capabilities=("voice_cloning",),
                estimated_download_bytes=2 * GiB,
            ),
            model(
                "chatterbox-multilingual",
                "Chatterbox Multilingual (500M)",
                license_name="MIT",
                license_url="https://huggingface.co/ResembleAI/chatterbox",
                usage_note=COMMERCIAL_MIT,
                capabilities=("voice_cloning", "multilingual"),
                estimated_download_bytes=3 * GiB,
            ),
            model(
                "chatterbox-en",
                "Chatterbox English",
                description="The original English-only Chatterbox model.",
                license_name="MIT",
                license_url="https://huggingface.co/ResembleAI/chatterbox",
                usage_note=COMMERCIAL_MIT,
                capabilities=("voice_cloning",),
                estimated_download_bytes=3 * GiB,
            ),
        ),
        estimated_download_bytes=4 * GiB,
        estimated_installed_bytes=8 * GiB,
    ),
    "magpie": ComponentPresentation(
        section=ComponentSection.TEXT_TO_SPEECH,
        order=90,
        summary="A multilingual local service with five expressive preset speakers.",
        guidance=(
            "All five speakers can speak every supported language. The first "
            "NeMo installation is comparatively large."
        ),
        languages=(
            "English",
            "Spanish",
            "German",
            "French",
            "Vietnamese",
            "Italian",
            "Mandarin Chinese",
            "Hindi",
            "Japanese",
        ),
        capabilities=(
            capability("voice_cloning", "Voice cloning", available=False),
            capability("prebuilt_voices", "Five pre-built voices"),
            capability("multilingual", "Multilingual"),
        ),
        models=(
            model(
                "magpie-tts-multilingual-357m",
                "Magpie TTS Multilingual 357M",
                license_name="NVIDIA Open Model License",
                license_url="https://huggingface.co/nvidia/magpie_tts_multilingual_357m",
                usage_note=(
                    "The model card marks this checkpoint ready for commercial "
                    "use under NVIDIA's terms."
                ),
                capabilities=("prebuilt_voices", "multilingual"),
                estimated_download_bytes=2 * GiB,
            ),
        ),
        estimated_download_bytes=5 * GiB,
        estimated_installed_bytes=10 * GiB,
    ),
    "crispasr": ComponentPresentation(
        section=ComponentSection.SPEECH_TO_TEXT,
        order=10,
        summary=(
            "One verified native transcription runtime with several selectable "
            "speech-recognition models."
        ),
        guidance=(
            "Whisper offers the broadest language coverage. Parakeet is fast "
            "and accurate for its supported languages. MOSS adds native speaker "
            "diarization. Models are downloaded on demand after the small native "
            "runtime is installed."
        ),
        languages=(
            "Whisper: 100 languages",
            "Parakeet: 25 European languages",
            "MOSS: multilingual auto-detection",
        ),
        capabilities=(
            capability("transcription", "Transcription"),
            capability("word_timestamps", "Word timestamps"),
            capability("speaker_diarization", "Speaker diarization", description="MOSS model"),
        ),
        models=(
            model(
                "whisper-large-v3",
                "Whisper large-v3",
                description="Broad multilingual recognition with DTW word timestamps.",
                license_name="Apache-2.0",
                license_url="https://huggingface.co/openai/whisper-large-v3",
                usage_note=COMMERCIAL_APACHE,
                capabilities=("transcription", "word_timestamps"),
                estimated_download_bytes=3 * GiB,
            ),
            model(
                "parakeet-tdt-0.6b-v3",
                "Parakeet TDT 0.6B v3",
                description="Fast 25-language recognition with word timestamps.",
                license_name="CC BY 4.0",
                license_url="https://huggingface.co/nvidia/parakeet-tdt-0.6b-v3",
                usage_note="Commercial use is permitted with attribution.",
                capabilities=("transcription", "word_timestamps"),
                estimated_download_bytes=1 * GiB,
            ),
            model(
                "moss-transcribe-diarize-0.9b",
                "MOSS Transcribe-Diarize 0.9B",
                description="Multilingual transcription with native speaker turns.",
                license_name="Apache-2.0",
                license_url="https://huggingface.co/OpenMOSS-Team/MOSS-Transcribe-Diarize",
                usage_note=COMMERCIAL_APACHE,
                capabilities=("transcription", "speaker_diarization"),
                estimated_download_bytes=2 * GiB,
            ),
        ),
        install_options=(
            ComponentInstallOption(
                key="engine",
                label="Default transcription model",
                description="The model is downloaded only when first used.",
                default="parakeet-tdt-0.6b-v3",
                choices=(
                    choice("whisper-large-v3", "Whisper large-v3 · broadest coverage"),
                    choice("parakeet-tdt-0.6b-v3", "Parakeet 0.6B · fast"),
                    choice("moss-transcribe-diarize-0.9b", "MOSS 0.9B · speaker diarization"),
                ),
            ),
            ComponentInstallOption(
                key="quantization",
                label="Model precision",
                description="Available choices depend on the selected model.",
                state_field="quantization",
                default="q8_0",
                choices=(
                    choice("f16", "FP16 · full precision"),
                    choice(
                        "q8_0",
                        "Q8_0",
                        requires={
                            "engine": (
                                "parakeet-tdt-0.6b-v3",
                                "moss-transcribe-diarize-0.9b",
                            )
                        },
                    ),
                    choice(
                        "q5_0",
                        "Q5_0",
                        requires={
                            "engine": (
                                "whisper-large-v3",
                                "parakeet-tdt-0.6b-v3",
                            )
                        },
                    ),
                    choice(
                        "q4_k",
                        "Q4_K",
                        requires={
                            "engine": (
                                "parakeet-tdt-0.6b-v3",
                                "moss-transcribe-diarize-0.9b",
                            )
                        },
                    ),
                ),
            ),
        ),
        estimated_download_bytes=None,
        estimated_installed_bytes=None,
        size_note=(
            "The native CrispASR runtime is chosen for this platform and compute "
            "setting; the plan shows its real archive size. The selected model "
            "is downloaded on first use; its separate estimate is shown above."
        ),
    ),
    "rvc": ComponentPresentation(
        section=ComponentSection.SPEECH_TO_SPEECH,
        order=10,
        summary="Convert generated or recorded speech into a trained target voice.",
        guidance=(
            "RVC is a post-processing engine. It uses compatible RVC voice "
            "models rather than creating speech directly from text."
        ),
        capabilities=(
            capability("voice_conversion", "Voice conversion"),
            capability("voice_cloning", "Voice cloning", available=False),
            capability("custom_models", "Custom RVC models"),
        ),
        estimated_download_bytes=3 * GiB,
        estimated_installed_bytes=7 * GiB,
    ),
    "text_recognition": ComponentPresentation(
        section=ComponentSection.DOCUMENTS,
        order=10,
        summary="Reads scanned PDFs. Needs about 630 MB.",
        guidance=(
            "Install this if you have books whose pages are pictures. Pandrator "
            "then reads the text on such pages when it cleans a source. It runs "
            "on the processor and needs no network once it is installed."
        ),
        languages=(
            "About 50 languages in the Latin alphabet, Chinese and Japanese by themselves",
            "Russian, Ukrainian, Bulgarian, Greek, Korean, Arabic, Hindi, Thai and others when "
            "you name the language in the cleaning settings",
        ),
        capabilities=(
            capability("scanned_pages", "Scanned pages"),
            capability("multilingual", "Multilingual"),
            capability("offline", "Works without a network"),
        ),
        estimated_download_bytes=sum(
            (package_sizes("linux").download_bytes, text_recognition_model_bytes())
        ),
        estimated_installed_bytes=sum(
            (package_sizes("linux").installed_bytes, text_recognition_model_bytes())
        ),
        size_provenance=SizeProvenance.MEASURED,
        size_note="Measured on Linux. On Windows it needs about 120 MB less.",
    ),
    "xtts_finetuning": ComponentPresentation(
        section=ComponentSection.TRAINING,
        order=10,
        summary="Prepare and fine-tune custom XTTS voices from your own recordings.",
        guidance=(
            "This is an advanced training tool and depends on XTTS. A capable "
            "CUDA GPU is strongly recommended."
        ),
        capabilities=(
            capability("model_training", "Voice model training"),
            capability("cuda_recommended", "CUDA recommended"),
        ),
        estimated_download_bytes=4 * GiB,
        estimated_installed_bytes=9 * GiB,
    ),
}


def _audio_cpp_models() -> tuple[ComponentModel, ...]:
    import json
    from pathlib import Path

    from ..audio_cpp_inventory import inventory
    from .audiocpp import MODEL_PACKAGES

    data = inventory()
    packages = {item["id"]: item for item in data["packages"]}
    existing = {item.id: item for item in PRESENTATIONS["audio_cpp"].models}
    metadata_path = Path(__file__).resolve().parents[1] / "audio_cpp_model_metadata.json"
    projection = json.loads(metadata_path.read_text(encoding="utf-8"))
    if projection.get("schema_version") != 1:
        raise RuntimeError("Unsupported generated audio.cpp metadata schema.")
    if projection.get("runtime_version") != data.get("runtime_version"):
        raise RuntimeError(
            "Generated audio.cpp metadata does not match the Manager inventory runtime."
        )
    projected_models = projection.get("models")
    if not isinstance(projected_models, dict):
        raise RuntimeError("Generated audio.cpp metadata has no model projection.")
    models = []
    for model_id, package in MODEL_PACKAGES.items():
        if package.role != "model":
            continue
        info = projected_models.get(model_id)
        if not isinstance(info, dict) or info.get("id") != model_id:
            raise RuntimeError(f"Generated audio.cpp metadata is missing model {model_id!r}.")
        raw = packages.get(model_id)
        if raw is None:
            raise RuntimeError(f"Manager inventory is missing installable model {model_id!r}.")
        size = (
            sum(item.get("size") or 0 for item in raw.get("weight_manifest", {}).get("files", []))
            or None
        )
        if info.get("estimated_download_bytes") != size:
            raise RuntimeError(f"Generated audio.cpp metadata has a stale size for {model_id!r}.")
        old = existing.get(model_id)
        label = info.get("label") or (old.label if old else package.label or model_id)
        description = info.get("description", "")
        license_info = info.get("license", {})
        if figures := measured_figures(model_id):
            info = {**info, "measured": figures}
        models.append(
            ComponentModel(
                id=model_id,
                label=label,
                description=description,
                license_name=license_info.get("name"),
                license_url=license_info.get("url"),
                usage_note=(
                    old.usage_note
                    if old and old.license_name == license_info.get("name")
                    else "Review the linked model licence before use."
                ),
                model_info=info,
                estimated_download_bytes=size,
                size_provenance=(SizeProvenance.PUBLISHED if size else SizeProvenance.UNKNOWN),
                capabilities=tuple(info.get("capabilities", [])),
            )
        )
    return tuple(
        sorted(
            models,
            key=lambda item: (
                not bool(item.model_info.get("recommended_for")),
                item.id,
            ),
        )
    )


def presentation_for(component_id: str) -> ComponentPresentation:
    try:
        if component_id == "audio_cpp":
            return replace(PRESENTATIONS[component_id], models=_audio_cpp_models())
        return PRESENTATIONS[component_id]
    except KeyError as error:  # pragma: no cover - every built-in is validated
        raise KeyError(f"Missing presentation metadata for {component_id}.") from error
