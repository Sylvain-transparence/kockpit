import assert from 'node:assert/strict';
import test from 'node:test';
import { createElement } from 'react';
import { renderToStaticMarkup } from 'react-dom/server';
import { createServer } from 'vite';

test('a warning step has a WARNING badge in the rules details header', async (t) => {
    const vite = await createServer({
        configFile: false,
        appType: 'custom',
        optimizeDeps: { noDiscovery: true },
        server: { middlewareMode: true, ws: false },
    });
    t.after(() => vite.close());

    const { default: DetailsPanel } = await vite.ssrLoadModule('/src/audits/tabs/rules/DetailsPanel.jsx');
    const step = { key: 'warn', name: 'Warn about missing information', error: 'WARNING' };
    const rule = { key: 'rule', name: 'Verify information', steps: [step] };
    const markup = renderToStaticMarkup(createElement(DetailsPanel, {
        node: { kind: 'step', step, rule, index: 0 },
    }));

    // The first span after the heading is the status badge, above the step details.
    const badge = markup.match(/<\/h3>(?:<\/div>|<div[^>]*>)*<span[^>]*>(.*?)<\/span>/);
    assert.ok(badge, 'the details header should contain a status badge');
    assert.match(badge[1], />WARNING$/);
});
