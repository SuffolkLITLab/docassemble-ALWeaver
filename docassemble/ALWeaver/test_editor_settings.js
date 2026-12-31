'use strict';

const assert = require('node:assert/strict');
const fs = require('node:fs');
const vm = require('node:vm');
const source = fs.readFileSync(__dirname + '/data/static/editor.js', 'utf8');
const settings = {
  computed: { al_form_type: 'Computed form' },
  sources: { title: 'metadata' },
  schema: [
    {
      fields: [
        { key: 'speak_text', kind: 'boolean' },
        { key: 'title' },
        { key: 'al_form_type' },
      ],
    },
  ],
  missing: [{ key: 'speak_text', source: 'code: |\n  # <test>' }],
};
const inputs = ['speak_text', 'title', 'al_form_type'].map((key) => ({
  getAttribute: () => key,
  dataset: key === 'title' ? {} : { settingChanged: 'true' },
  checked: false,
  value: 'normalized',
}));
const context = vm.createContext({
  state: { assemblyLineSettings: settings },
  document: { querySelectorAll: () => inputs },
  esc: (value) => value.replaceAll('<', '&lt;'),
});
for (const name of ['collectAssemblyLineSettings', '_settingSourceHtml']) {
  const start = source.indexOf('  function ' + name + '(');
  const end = source.indexOf('\n  }', start) + 4;
  assert.ok(start >= 0 && end > start);
  vm.runInContext(source.slice(start, end), context);
}
assert.deepEqual(
  { ...context.collectAssemblyLineSettings() },
  { speak_text: false },
);
assert.match(
  context._settingSourceHtml({ key: 'speak_text' }),
  /code: \|\n  # &lt;test>/,
);
assert.doesNotMatch(context._settingSourceHtml({ key: 'title' }), /<details/);
