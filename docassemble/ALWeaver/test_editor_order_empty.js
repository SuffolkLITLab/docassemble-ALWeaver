'use strict';

const assert = require('node:assert/strict');
const fs = require('node:fs');
const vm = require('node:vm');
const source = fs.readFileSync(`${__dirname}/data/static/editor.js`, 'utf8');
const state = { orderSteps: [], orderFilter: 'zzz', orderBuilderLoading: true };
const canvasContent = {};
const timeline = {
  classList: {
    toggle(name, active) {
      assert.equal(name, 'editor-order-timeline-filtering');
      timeline.filtered = active;
    },
  },
  querySelectorAll: () => [],
};
const context = vm.createContext({
  state,
  canvasContent,
  _orderSortables: [],
  getOrderTargets: () => [],
  getBlockById: (id) => id && { id },
  syncActiveOrderStepMap() {},
  esc: String,
  document: {
    getElementById: (id) => (id === 'order-sortable-list' ? timeline : null),
  },
});
for (const name of [
  'renderOrderBuilder',
  'renderOrderInsertRow',
  'renderOrderStepTree',
  'applyOrderFilter',
]) {
  const start = source.indexOf(`  function ${name}(`);
  const end = source.indexOf('\n  }', start) + 4;
  assert.ok(start >= 0 && end > start, name);
  vm.runInContext(source.slice(start, end), context);
}

function render() {
  context.renderOrderBuilder();
  return canvasContent.innerHTML;
}

const loading = render();
assert.match(loading, /Loading interview order/);
assert.doesNotMatch(
  loading,
  /order-step-filter|data-open-add-step|mandatory|No order steps/,
);
assert.equal(state.orderFilter, 'zzz');

state.orderSteps = [{ kind: 'screen', invoke: 'tree_name' }];
assert.equal(render(), loading);
assert.equal(timeline.filtered, undefined);

state.orderSteps = [];
state.orderBuilderLoading = false;
const missing = render();
assert.equal(state.orderFilter, '');
assert.match(missing, /editor-order-timeline-empty/);
assert.match(missing, /data-insert-index="0"/);
assert.match(missing, /id="generate-draft-order"/);
assert.match(
  missing,
  /Save order<\/strong> creates a mandatory <code[^>]*>interview_order<\/code> code block/,
);
assert.match(
  missing,
  /<details[^>]*><summary>Manual YAML example<\/summary>.*mandatory: True[\s\S]*interview_order = True<\/pre><\/details>/s,
);
assert.doesNotMatch(
  missing,
  /order-step-filter|order-filter-empty|No order steps/,
);

state.activeOrderBlockId = 'interview_order_form';
state.orderFilter = 'stale';
const existing = render();
assert.equal(state.orderFilter, '');
assert.match(existing, /editor-order-timeline-empty/);
assert.match(existing, /No order steps yet/);
assert.match(existing, /data-insert-index="0"/);
assert.doesNotMatch(
  existing,
  /mandatory|<details|order-step-filter|order-filter-empty/,
);

state.orderSteps = [{ kind: 'screen', invoke: 'tree_name' }];
state.orderFilter = 'tree';
context.renderOrderStepTree = () => 'tree_name';
const populated = render();
assert.match(populated, /id="order-step-filter"[^>]*value="tree"/);
assert.match(populated, /id="order-filter-empty"/);
assert.doesNotMatch(
  populated,
  /editor-order-timeline-empty|mandatory|No order steps/,
);
assert.equal(timeline.filtered, true);
state.orderFilter = '';
context.applyOrderFilter();
assert.equal(timeline.filtered, false);
