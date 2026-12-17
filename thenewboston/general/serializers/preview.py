from rest_framework import serializers


class PreviewField(serializers.ImageField):
    """
    The small version of the image in `image_field`, made in the background by `refresh_previews()`. It is null until
    then, after the image is replaced, and when the image has no smaller version. Clients then show the image itself.
    """

    def __init__(self, *, image_field, **kwargs):
        self.image_field = image_field
        super().__init__(read_only=True, **kwargs)

    def get_attribute(self, instance):
        preview = super().get_attribute(instance)
        image = getattr(instance, self.image_field)
        is_current = bool(image) and getattr(instance, f'{self.source}_source') == image.name
        return preview if is_current else None
