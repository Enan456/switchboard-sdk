"""The agent bridge: tier-aware background jobs against OpenAI-compatible chat-completions backends."""
from switchboard_sdk.agents.bridge import DEFAULT_MODEL, AgentBridge, BridgeDenied, BridgeError, Job
from switchboard_sdk.agents.fastllm import ChatCompletions, FastLLM, FastLLMError

__all__ = ["AgentBridge", "BridgeDenied", "BridgeError", "ChatCompletions", "DEFAULT_MODEL", "FastLLM",
           "FastLLMError", "Job"]
