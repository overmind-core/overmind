import base64
import binascii

from django.core.exceptions import ValidationError
from django.core.files.uploadedfile import SimpleUploadedFile
from django.forms import ImageField

from overbae.core.errors import InputValidationError

PIXEL_ICONS = {
    "agent",
    "eval",
    "finetuning",
    "models",
    "dataset",
    "code",
    "analytics",
    "workshop",
    "algorithm",
    "chart",
    "docs",
    "file",
    "folder",
    "gitBranch",
    "integrations",
    "model",
    "observability",
    "project",
    "search",
    "server",
    "target",
    "terminal",
    "trophy",
    "zap",
}
LIBRARY_ICONS = {
    "robot-head",
    "robot-standing",
    "face-content",
    "brain-outline",
    "eye-open-filled",
    "star-five-filled",
    "four-point-star",
    "target-bullseye-01",
    "crosshair-circle",
    "globe-grid-circle",
    "potion-bottle-flask",
    "rocket-missile-diagonal",
    "diamond-gem-outline",
    "heart-filled-large",
    "lotus-flower",
    "half-moon-crescent",
    "sun-burst-spiky",
    "flame-fire",
    "key-simple",
    "gear-cog-circle",
    "dice-cube-three",
    "feather-leaf-filled",
    "cloud-lightning-bolt",
    "shield-leaf-emblem",
}


def validate_icon(value):
    if (
        value in PIXEL_ICONS
        or value.removeprefix("library:") in LIBRARY_ICONS
        and value.startswith("library:")
    ):
        return value
    prefix = "data:image/png;base64,"
    if not value.startswith(prefix) or len(value) > 90000:
        raise InputValidationError("Choose a library icon or upload a PNG image.")
    try:
        raw = base64.b64decode(value[len(prefix) :], validate=True)
        image = ImageField().clean(SimpleUploadedFile("icon.png", raw, content_type="image/png"))
        if image.image.format != "PNG" or max(image.image.size) > 256:
            raise InputValidationError(
                "Uploaded icons must be PNG images no larger than 256 pixels."
            )
    except (ValueError, binascii.Error, ValidationError) as error:
        raise InputValidationError("The uploaded icon is not a valid PNG image.") from error
    return value
