import os
import unittest
from types import SimpleNamespace
from unittest.mock import Mock, patch

from ci_shard import pytest_collection_modifyitems


class ShardTests(unittest.TestCase):
    def select(self, paths, index, count):
        config = Mock()
        items = [SimpleNamespace(path=path) for path in paths]
        with patch.dict(os.environ, CI_SHARD_INDEX=str(index), CI_SHARD_COUNT=str(count)):
            pytest_collection_modifyitems(config, items)
        selected = [item.path for item in items]
        skipped = config.hook.pytest_deselected.call_args.kwargs['items']
        self.assertCountEqual(selected + [item.path for item in skipped], paths)
        return selected

    def test_shards_cover_every_test_once_and_keep_files_together(self):
        paths = ['c', 'a', 'b', 'd', 'a', 'e', 'e']
        self.assertEqual(self.select(paths, 0, 3), ['a', 'd', 'a'])
        self.assertEqual(self.select(paths, 1, 3), ['b', 'e', 'e'])
        self.assertEqual(self.select(paths, 2, 3), ['c'])
        self.assertEqual(self.select(paths, 0, 1), paths)

    def test_bad_shard_configuration_fails(self):
        for index, count in [(-1, 3), (3, 3), (0, 0)]:
            with self.subTest(index=index, count=count), self.assertRaises(ValueError):
                self.select(['a'], index, count)
