from dataclasses import dataclass

from django.db.models import Count, F, Window
from rest_framework.exceptions import NotFound
from rest_framework.utils.urls import remove_query_param, replace_query_param


@dataclass
class MergedPage:
    """One page of a list that is made of several kinds of records, newest first."""

    # Records of all kinds together
    count: int
    # Records of each kind, by the name of the kind
    counts: dict
    # The position right after the last record of the page
    limit: int
    number: int
    # The records of the page as `(date, name of the kind, key)`
    rows: list

    def get_ids(self, name):
        return [pk for _, row_name, pk in self.rows if row_name == name]

    def get_links(self, request, paginator):
        url = request.build_absolute_uri()
        page_parameter = paginator.page_query_param

        if self.number <= 1:
            previous = None
        elif self.number == 2:
            previous = remove_query_param(url, page_parameter)
        else:
            previous = replace_query_param(url, page_parameter, self.number - 1)

        return {
            'next': replace_query_param(url, page_parameter, self.number + 1) if self.limit < self.count else None,
            'previous': previous,
        }


def get_page_number(request, paginator):
    try:
        page_number = int(request.query_params.get(paginator.page_query_param, 1))
    except ValueError:
        raise NotFound('Invalid page.')

    if page_number < 1:
        raise NotFound('Invalid page.')

    return page_number


def read_merged_page(request, paginator, querysets):
    """
    Reads one page of several kinds of records as one list, newest first.

    `querysets` maps the name of each kind to its records and the name of their date field. Only the dates and the
    keys of the records are read here, the caller reads what it shows of the records that made it onto the page.
    """
    page_size = paginator.get_page_size(request)
    page_number = get_page_number(request, paginator)
    # A page of the merged list never needs more than this many records of a kind, so the records read do not
    # grow with the length of the history
    limit = page_number * page_size

    counts = {}
    rows = []
    for name, (queryset, date_field) in querysets.items():
        kind_rows = list(
            queryset.annotate(total=Window(expression=Count('pk')))
            .order_by(F(date_field).desc(), '-pk')
            .values_list(date_field, 'pk', 'total')[:limit]
        )
        counts[name] = kind_rows[0][2] if kind_rows else 0
        rows.extend((timestamp, name, pk) for timestamp, pk, _ in kind_rows)

    count = sum(counts.values())
    offset = limit - page_size
    if page_number > 1 and offset >= count:
        raise NotFound('Invalid page.')

    rows.sort(reverse=True)
    return MergedPage(count=count, counts=counts, limit=limit, number=page_number, rows=rows[offset:limit])
