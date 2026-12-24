import re

from .config import ConfigLoader

# Matched as a whole string, not parsed: URL parsers disagree on inputs like "https://evil.com\\@api.bfl.ai/"
BFL_URL = re.compile(r"https://([a-z0-9-]+\.)*bfl\.(ai|ml)(/[a-z0-9._/-]*)?", re.IGNORECASE)


def check_base_url(base_url):
    """Reject hosts other than BFL's.

    A shared workflow carries its base_url, and with x_key left empty the key from config.ini is sent
    there. Only the machine's owner can edit config.ini, so its own BASE_URL is always accepted.
    """
    if BFL_URL.fullmatch(base_url) or base_url.rstrip("/") == ConfigLoader().get_key("API", "BASE_URL").rstrip("/"):
        return
    raise ValueError(
        f"base_url '{base_url}' is not a BFL address (https://*.bfl.ai), so your API key was not sent there. "
        "To use your own proxy, set BASE_URL in this package's config.ini."
    )


class FluxConfig_BFL:
    """
    Configuration node for BFL API settings.
    Provides optional configuration that can be connected to other nodes.
    If not connected, nodes will use the default file-based configuration.
    """
    
    @classmethod
    def INPUT_TYPES(cls):
        return {
            "required": {
                "x_key": ("STRING", {
                    "default": "", 
                    "multiline": False,
                    "placeholder": "Enter your BFL API key"
                }),
                "base_url": ("STRING", {
                    "default": "https://api.bfl.ai/v1/",
                    "multiline": False,
                    "placeholder": "Base API URL",
                    "tooltip": "BFL addresses only (https://*.bfl.ai). For your own proxy, set BASE_URL in config.ini"
                }),
            },
            "optional": {
                "region": (["none", "us", "eu"], {
                    "default": "none",
                    "tooltip": "Regional endpoint for finetuning operations"
                })
            }
        }
    
    RETURN_TYPES = ("BFL_CONFIG",)
    RETURN_NAMES = ("config",)
    FUNCTION = "create_config"
    CATEGORY = "BFL/Config"
    
    def create_config(self, x_key, base_url, region="none"):
        """Create a configuration object with the provided settings."""
        base_url = base_url.strip() or "https://api.bfl.ai/v1/"
        check_base_url(base_url)

        # Regional endpoints for finetuning (required by BFL API)
        regional_endpoints = {
            "us": "https://api.us.bfl.ai",
            "eu": "https://api.eu.bfl.ai"
        }
        
        config = {
            "x_key": x_key.strip() if x_key.strip() else None,
            "base_url": base_url,
            "regional_endpoints": regional_endpoints,
            "default_region": region if region != "none" else None
        }
        
        return (config,)


def get_config_loader(config_override=None):
    """
    Get a ConfigLoader instance with optional config override.
    
    Args:
        config_override: Optional config dict from FluxConfig_BFL node
        
    Returns:
        ConfigLoader instance
    """
    return ConfigLoader(config_override)


# Node mappings for ComfyUI
NODE_CLASS_MAPPINGS = {
    "FluxConfig_BFL": FluxConfig_BFL,
}

NODE_DISPLAY_NAME_MAPPINGS = {
    "FluxConfig_BFL": "Flux Config (BFL)",
}
