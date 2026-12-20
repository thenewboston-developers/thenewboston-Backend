"""Opt-in pytest plugin for the GitHub Actions matrix. Local test discovery is unchanged."""

import os


def pytest_collection_modifyitems(config, items):
    index = int(os.environ['CI_SHARD_INDEX'])
    count = int(os.environ['CI_SHARD_COUNT'])
    if not 0 <= index < count:
        raise ValueError('Invalid CI shard index or count')

    # Interleave files so expensive suites (especially Tribes) span all jobs.
    # Use pytest's own collection so new tests are included automatically.
    paths = sorted({item.path for item in items})
    selected = set(paths[index::count])
    deselected = [item for item in items if item.path not in selected]
    items[:] = [item for item in items if item.path in selected]
    config.hook.pytest_deselected(items=deselected)
