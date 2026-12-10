"""Keep the tests out of the macOS Dock. GStreamer makes every Python process that uses it a normal app with an icon."""

import os
import sys

if sys.platform == "darwin":
    try:
        from AppKit import NSApplication, NSApplicationActivationPolicyProhibited
    except ImportError:
        pass
    else:
        NSApplication.sharedApplication().setActivationPolicy_(NSApplicationActivationPolicyProhibited)
        os.environ["GST_REGISTRY_FORK"] = "no"  # the plugin scan would start another Python app
