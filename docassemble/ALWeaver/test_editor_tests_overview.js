'use strict';

const assert = require('node:assert/strict');
const fs = require('node:fs');
const vm = require('node:vm');

const source = fs.readFileSync(`${__dirname}/data/static/editor.js`, 'utf8');
const managed = 'weaver_it_runs.feature';
const state = {
  project: 'Orchard',
  currentView: 'interview',
  canvasMode: 'tests-overview',
};
const button = { focus: () => focusCount++ };
const document = { activeElement: {} };
let focusCount = 0;
const canvasContent = {
  querySelector(selector) {
    assert.equal(selector, '[data-new-kiln-test]');
    return button;
  },
};
const context = vm.createContext({
  state,
  canvasContent,
  document,
  esc: String,
  routeSequence: 1,
  isSupersededRequest: () => false,
});
for (const name of [
  'loadKilnTestsOverview',
  'focusNewKilnTest',
  'renderTestsOverview',
]) {
  const start = source.indexOf(`  function ${name}(`);
  const end = source.indexOf('\n  }', start) + 4;
  assert.ok(start >= 0 && end > start);
  vm.runInContext(source.slice(start, end), context);
}

function checkAction(empty, populated) {
  const html = canvasContent.innerHTML;
  assert.equal(html.match(/data-new-kiln-test/g)?.length, 1);
  assert.equal(html.includes('>New</button>'), !empty);
  assert.equal(html.includes('Create your first test'), empty);
  assert.equal(html.includes('definitions for every generated screen'), empty);
  assert.equal(html.includes('keep ALKiln tests in sync'), populated);
}

async function load(response, focused = true) {
  const count = focusCount;
  context.apiGet = async (path, options) => {
    assert.equal(path, '/api/kiln-tests?project=Orchard');
    assert.equal(options.staleKey, 'kiln-tests-overview');
    return response;
  };
  const pending = context.loadKilnTestsOverview();
  assert.match(canvasContent.innerHTML, /Loading tests/);
  checkAction(false, false);
  assert.equal(focusCount, count);
  document.activeElement = focused ? button : {};
  await pending;
  document.activeElement = {};
  assert.equal(focusCount, count + Number(focused));
  return canvasContent.innerHTML;
}

(async () => {
  context.renderTestsOverview();
  checkAction(false, false);
  await load({ success: true, data: { tests: [] } });
  checkAction(true, false);

  const custom = await load(
    { success: true, data: { tests: ['tree.feature'] } },
    false,
  );
  checkAction(false, true);
  assert.match(custom, /Custom test/);
  assert.doesNotMatch(custom, /Weaver-managed/);

  for (const enabled of [true, false]) {
    const html = await load({
      success: true,
      data: { tests: [managed], managed_accessibility_enabled: enabled },
    });
    checkAction(false, true);
    assert.match(html, /Weaver-managed/);
    assert.match(html, /Review &amp; sync/);
    assert.ok(
      html.includes(enabled ? 'Accessibility on' : 'Accessibility off'),
    );
  }

  for (const failure of [{ success: false }, { success: true, data: {} }]) {
    assert.match(await load(failure), /role="alert">Unable to list tests/);
    checkAction(false, false);
  }
})();
