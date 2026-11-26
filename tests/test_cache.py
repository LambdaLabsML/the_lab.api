"""Deterministic response-cache concurrency, invalidation and identity contracts."""
from concurrent.futures import Future, ThreadPoolExecutor
from threading import Event
from unittest import TestCase
from unittest.mock import patch

from the_lab import cache
from the_lab.app_services import CacheNamespace


class _VersionedStore:
    version = 0


class ResponseCacheTests(TestCase):
    def setUp(self):
        cache.clear()
        self.addCleanup(cache.clear)
        self.store = _VersionedStore()
        p = patch.object(cache, '_namespace', side_effect=lambda: CacheNamespace(self.store, self.store.version))
        p.start(); self.addCleanup(p.stop)

    def wait(self, event):
        self.assertTrue(event.wait(3), 'worker did not reach the synchronization point')

    def observed_future(self, waiting):
        class ObservedFuture(Future):
            def result(self, timeout=None):
                waiting.set()
                return super().result(timeout)
        return ObservedFuture

    def test_concurrent_misses_share_the_result_without_timer_threads(self):
        entered, release, waiting = Event(), Event(), Event()
        value = object()
        calls = []

        @cache.cached_response(lambda key: (key,))
        def read(key):
            calls.append(key); entered.set()
            if not release.wait(3):
                raise TimeoutError('test did not release leader')
            return value

        with patch.object(cache, 'Future', self.observed_future(waiting)), patch('threading.Timer', side_effect=AssertionError('unexpected timer')):
            with ThreadPoolExecutor(max_workers=2) as pool:
                leader = pool.submit(read, 'same'); self.wait(entered)
                follower = pool.submit(read, 'same'); self.wait(waiting)
                release.set()
                self.assertIs(leader.result(3), value)
                self.assertIs(follower.result(3), value)
            self.assertIs(read('same'), value)
        self.assertEqual(calls, ['same'])
        self.assertEqual(len(cache._inflight), 0)

    def test_clear_retires_leader_without_stranding_followers_or_overwriting_new_value(self):
        entered, release, waiting = Event(), Event(), Event()
        calls = []
        old, new = object(), object()

        @cache.cached_response(lambda: ())
        def read():
            calls.append(1)
            if len(calls) == 1:
                entered.set()
                if not release.wait(3):
                    raise TimeoutError('test did not release leader')
                return old
            return new

        with patch.object(cache, 'Future', self.observed_future(waiting)):
            with ThreadPoolExecutor(max_workers=2) as pool:
                leader = pool.submit(read); self.wait(entered)
                follower = pool.submit(read); self.wait(waiting)
                cache.clear()
                self.assertIs(read(), new)
                release.set()
                self.assertIs(leader.result(3), old)
                self.assertIs(follower.result(3), old)
        self.assertIs(read(), new)
        self.assertEqual(len(calls), 2)
        self.assertEqual(cache.size(), 1)
        self.assertEqual(len(cache._inflight), 0)

    def test_errors_reach_every_waiter_and_next_call_retries(self):
        entered, release, waiting = Event(), Event(), Event()
        calls = []
        failure = ValueError('synthetic read failure')

        @cache.cached_response(lambda: ())
        def read():
            calls.append(1)
            if len(calls) == 1:
                entered.set()
                if not release.wait(3):
                    raise TimeoutError('test did not release leader')
                raise failure
            return 'recovered'

        with patch.object(cache, 'Future', self.observed_future(waiting)), patch('threading.Timer', side_effect=AssertionError('unexpected timer')):
            with ThreadPoolExecutor(max_workers=2) as pool:
                leader = pool.submit(read); self.wait(entered)
                follower = pool.submit(read); self.wait(waiting)
                release.set()
                for result in (leader, follower):
                    self.assertIs(result.exception(3), failure)
            self.assertEqual(read(), 'recovered')
            self.assertEqual(read(), 'recovered')
        self.assertEqual(len(calls), 2)
        self.assertEqual(len(cache._inflight), 0)

    def test_cleared_failed_flight_does_not_remove_a_successful_retry(self):
        entered, release, waiting = Event(), Event(), Event()
        failure = ValueError('retired flight')
        calls = []

        @cache.cached_response(lambda: ())
        def read():
            calls.append(1)
            if len(calls) == 1:
                entered.set()
                if not release.wait(3):
                    raise TimeoutError('test did not release leader')
                raise failure
            return 'new generation'

        with patch.object(cache, 'Future', self.observed_future(waiting)):
            with ThreadPoolExecutor(max_workers=2) as pool:
                leader = pool.submit(read); self.wait(entered)
                follower = pool.submit(read); self.wait(waiting)
                cache.clear()
                self.assertEqual(read(), 'new generation')
                release.set()
                self.assertIs(leader.exception(3), failure)
                self.assertIs(follower.exception(3), failure)
        self.assertEqual(read(), 'new generation')
        self.assertEqual(len(calls), 2)
        self.assertEqual(len(cache._inflight), 0)

    def test_store_identity_and_version_invalidate_even_at_matching_versions(self):
        calls = []

        @cache.cached_response(lambda: ())
        def read():
            result = (self.store, self.store.version)
            calls.append(result)
            return result

        first = read(); self.assertIs(read(), first)
        self.store.version = 1
        changed = read(); self.assertIsNot(changed, first)
        self.store = _VersionedStore(); self.store.version = 1
        replacement = read(); self.assertIsNot(replacement, changed)
        self.assertIs(replacement[0], self.store)
        self.assertEqual(len(calls), 3)
        self.assertEqual(cache.size(), 1)

    def test_same_store_with_a_distinct_binding_identity_cannot_reuse_a_response(self):
        calls = []
        @cache.cached_response(lambda: ())
        def read():
            calls.append(1)
            return len(calls)
        with patch.object(cache, '_namespace', return_value=CacheNamespace(self.store, 0, 'scope-a')):
            self.assertEqual(read(), 1)
            self.assertEqual(read(), 1)
        with patch.object(cache, '_namespace', return_value=CacheNamespace(self.store, 0, 'scope-b')):
            self.assertEqual(read(), 2)
        self.assertEqual(calls, [1, 1])

    def test_replacing_store_during_a_flight_does_not_publish_the_old_result(self):
        entered, release = Event(), Event()
        old_store = self.store

        @cache.cached_response(lambda: ())
        def read():
            current = self.store
            if current is old_store:
                entered.set()
                if not release.wait(3):
                    raise TimeoutError('test did not release leader')
            return current

        with ThreadPoolExecutor(max_workers=1) as pool:
            leader = pool.submit(read); self.wait(entered)
            self.store = _VersionedStore()
            self.assertIs(read(), self.store)
            release.set()
            self.assertIs(leader.result(3), old_store)
        self.assertIs(read(), self.store)
        self.assertEqual(cache.size(), 1)

    def test_distinct_functions_with_the_same_name_do_not_collide(self):
        def make(value):
            @cache.cached_response(lambda: ())
            def read():
                return value
            return read
        self.assertEqual(make('first')(), 'first')
        self.assertEqual(make('second')(), 'second')

    def test_none_is_cached_and_fifo_storage_is_bounded(self):
        calls = []

        @cache.cached_response(lambda key: (key,))
        def read(key):
            calls.append(key)
            return None

        with patch.object(cache, '_MAX', 2):
            self.assertIsNone(read(1)); self.assertIsNone(read(1))
            self.assertEqual(calls, [1])
            read(2); read(3)
            self.assertEqual(cache.size(), 2)
            read(1)
        self.assertEqual(calls, [1, 2, 3, 1])
