from django.db.models import F

from thenewboston.social.models import Comment, Post


def get_comment_tips(currency):
    """
    The comments that tipped the owner of a post in the currency, which may be a currency, its key or a reference
    to one.
    """
    return Comment.objects.filter(price_amount__isnull=False, price_currency=currency).exclude(owner=F('post__owner'))


def get_post_transfers(currency):
    """The posts that sent coins of the currency to another member. Coins only move when a post names a recipient."""
    return Post.objects.filter(price_amount__isnull=False, price_currency=currency, recipient__isnull=False).exclude(
        owner=F('recipient')
    )
