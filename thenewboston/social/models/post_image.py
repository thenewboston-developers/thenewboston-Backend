from django.db import models, transaction

from thenewboston.general.models import CreatedModified


class PostImage(CreatedModified):
    owner = models.ForeignKey('users.User', on_delete=models.CASCADE, related_name='post_images')
    # Images are uploaded one request at a time before the post is saved, so an image has no post until the post
    # that lists it is created or updated. Images that never get one are removed by `delete_unattached_post_images`.
    post = models.ForeignKey('social.Post', on_delete=models.CASCADE, related_name='images', blank=True, null=True)
    image = models.ImageField(upload_to='images/')
    thumbnail = models.ImageField(upload_to='images/previews/', blank=True, editable=False)
    width = models.PositiveIntegerField(null=True, editable=False)
    height = models.PositiveIntegerField(null=True, editable=False)
    preview_retry_at = models.DateTimeField(null=True, editable=False)
    position = models.PositiveSmallIntegerField(default=0)

    class Meta:
        ordering = ('position', 'id')
        indexes = [
            models.Index(
                fields=['created_date'],
                condition=models.Q(post__isnull=True),
                name='unattached_post_image_idx',
            ),
        ]

    def __str__(self):
        return f'Image {self.pk} of post {self.post_id}' if self.post_id else f'Unattached image {self.pk}'

    def discard_preview(self):
        if self.thumbnail:
            storage, name = self.thumbnail.storage, self.thumbnail.name
            transaction.on_commit(lambda: storage.delete(name), robust=True)

    def save(self, *args, **kwargs):
        fields = kwargs.get('update_fields')
        if self.pk and (fields is None or 'image' in fields) and not self.image._committed:
            # Both the admin and the single-image API can replace the original.
            with transaction.atomic():
                previous = PostImage.objects.select_for_update().get(pk=self.pk)
                previous.discard_preview()
                self.thumbnail = ''
                self.width = self.height = self.preview_retry_at = None
                if fields is not None:
                    kwargs['update_fields'] = {*fields, 'thumbnail', 'width', 'height', 'preview_retry_at'}
                return super().save(*args, **kwargs)
        return super().save(*args, **kwargs)
