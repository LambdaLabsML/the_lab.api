import { test } from 'node:test';
import assert from 'node:assert/strict';
import { createRequire } from 'node:module';
import { fileURLToPath } from 'node:url';

const require = createRequire(new URL('../dashboard/package.json', import.meta.url));
const { buildSync } = require('esbuild');
const { outputFiles } = buildSync({
  entryPoints: [fileURLToPath(new URL('../dashboard/src/components/ui/primitives.tsx', import.meta.url))],
  bundle: true,
  format: 'esm',
  platform: 'node',
  write: false,
});
const { IconButton } = await import(`data:text/javascript;base64,${Buffer.from(outputFiles[0].text).toString('base64')}`);

test('IconButton forwards disabled and accessibility attributes to its native button', () => {
  const onClick = () => {};
  const button = IconButton({
    disabled: true,
    onClick,
    'aria-label': 'Refresh queue',
    children: 'Refresh',
  });
  assert.equal(button.type, 'button');
  assert.equal(button.props.type, 'button');
  assert.equal(button.props.disabled, true);
  assert.equal(button.props.onClick, onClick);
  assert.equal(button.props['aria-label'], 'Refresh queue');
});

test('IconButton can be enabled again when a save or refresh finishes', () => {
  const button = IconButton({ disabled: false, children: 'Save', active: true, outlined: true });
  assert.equal(button.props.disabled, false);
  assert.match(button.props.class, /is-active/);
  assert.match(button.props.class, /ui-btn--outlined/);
});
