"""Bounded previews preserve full-source credential redaction semantics."""
from unittest.mock import patch

import pytest

from the_lab.client_views import redacted_excerpt, redact_text


@pytest.mark.parametrize('source', [
    '',
    'ordinary research result',
    'ordinary prefix ' * 30 + 'password=fixture',
    'password=fixture ordinary suffix',
    'prefix PASSword = "fixture with spaces" suffix',
    '--api-key fixture --model ordinary',
    '--access-token=fixture',
    '{"apiKey":"fixture", "score": 1}',
    'prefix AUTH: fixture',
    'Cookie: fixture',
    'Bearer fixture',
    'Bearer\tfixture',
    'BEARER  \tfixture',
    'Basic\nfixture',
    'basic \r\n\tfixture',
    'https://user:' + 'fixture-' * 40 + '@example.test/resource',
    'prefix https://' + 'username-' * 40 + ':fixture@example.test/resource',
    'prefix HTTP://user:fixture@example.test/resource',
    'token_count=12 input_tokens=15 token_budget=100',
    'monkey and basic research are harmless',
])
def test_every_excerpt_boundary_matches_full_redaction(source):
    safe = redact_text(source)
    for limit in range(-len(source) - 2, len(source) + 3):
        assert redacted_excerpt(source, limit) == safe[:limit], (source, limit)


@pytest.mark.parametrize('scheme', ['Bearer', 'Basic', 'BEARER', 'basic'])
@pytest.mark.parametrize('space', [' ', '\t', '  ', '\n', ' \t\r\n'])
def test_auth_schemes_use_the_regex_whitespace_contract(scheme, space):
    source = scheme + space + 'fixture'
    assert redact_text(source) == scheme + ' [REDACTED]'
    assert redacted_excerpt(source, len(scheme) + 1) == scheme + ' '


def test_marker_free_prefix_does_not_scan_or_redact_the_source_suffix():
    class NoFullScan(str):
        def lower(self):
            raise AssertionError('the full source was scanned')

    prefix = 'ordinary result ' * 10
    source = NoFullScan(prefix + ('body ' * 200_000) + 'password=fixture')
    with patch('the_lab.client_views.redact_text', side_effect=AssertionError('the full source was redacted')):
        assert redacted_excerpt(source, len(prefix)) == prefix
        assert redacted_excerpt(source, 0) == ''


def test_negative_limits_keep_full_redaction_slice_semantics():
    source = 'ordinary prefix password=fixture'
    with patch('the_lab.client_views.redact_text', wraps=redact_text) as redact:
        assert redacted_excerpt(source, -1) == 'ordinary prefix password=[REDACTED'
    redact.assert_called_once_with(source)
