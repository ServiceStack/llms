from .anthropic import install_anthropic
from .cerebras import install_cerebras
from .chutes import install_chutes
from .codex import install_codex
from .fireworks import install_fireworks
from .google import install_google
from .mistral import install_mistral
from .nvidia import install_nvidia
from .openai import install_openai
from .openrouter import install_openrouter
from .zai import install_zai
from .llmspy import install_llmspy


def install(ctx):
    install_anthropic(ctx)
    install_cerebras(ctx)
    install_chutes(ctx)
    install_codex(ctx)
    install_fireworks(ctx)
    install_google(ctx)
    install_mistral(ctx)
    install_nvidia(ctx)
    install_openai(ctx)
    install_openrouter(ctx)
    install_zai(ctx)
    install_llmspy(ctx)


__install__ = install
