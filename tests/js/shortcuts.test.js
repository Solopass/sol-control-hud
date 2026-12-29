'use strict';
const test = require('node:test');
const assert = require('node:assert/strict');
const { _isTypingTarget } = require('../../sol_control_hud/views/web/static/app/shortcuts.js');

test('_isTypingTarget guards form inputs and contentEditable', () => {
  assert.equal(_isTypingTarget(null), false);
  assert.equal(_isTypingTarget({ tagName: 'DIV', isContentEditable: false }), false);
  assert.equal(_isTypingTarget({ tagName: 'BUTTON', isContentEditable: false }), false);
  assert.equal(_isTypingTarget({ tagName: 'INPUT', isContentEditable: false }), true);
  assert.equal(_isTypingTarget({ tagName: 'TEXTAREA', isContentEditable: false }), true);
  assert.equal(_isTypingTarget({ tagName: 'SELECT', isContentEditable: false }), true);
  assert.equal(_isTypingTarget({ tagName: 'DIV', isContentEditable: true }), true);
});
