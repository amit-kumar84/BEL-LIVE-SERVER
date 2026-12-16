const test = require('node:test');
const assert = require('node:assert/strict');
const { FOCUS_RETURN_DELAY_MS, shouldRestoreWindow } = require('./window-policy.cjs');

test('focus return should happen after exactly two minutes', () => {
  assert.equal(FOCUS_RETURN_DELAY_MS, 2 * 60 * 1000);
});

test('window restoration should happen only after focus is lost', () => {
  assert.equal(shouldRestoreWindow({ isQuitting: false, isWindowFocused: false, isMinimized: true }), true);
  assert.equal(shouldRestoreWindow({ isQuitting: false, isWindowFocused: true, isMinimized: false }), false);
});
