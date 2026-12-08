const { test, expect } = require('@playwright/test');
const fs = require('fs/promises');
const AxeBuilder = require('@axe-core/playwright').default;
const { answerActionDialog } = require('./action-dialog-helper');

const workspace = 'ledger-e2e';
const memories = [
  {
    id: 'mem_database',
    title: 'Database choice',
    content: 'Postgres 16 is the main database.',
    memory_type: 'semantic',
    ingested_at: Date.now() / 1000,
  },
  {
    id: 'mem_safety',
    title: 'Safe rendering',
    content: '<img src=x onerror="window.__ledgerXss=true"> remains inert text.',
    memory_type: 'procedural',
    ingested_at: Date.now() / 1000,
  },
];

function license() {
  return {
    plan: 'local',
    features: [],
    known_features: {},
    cloud_managed: true,
    cloud_access_active: false,
    access_state: 'inactive',
    plan_source: 'local',
    trial: { used: false, active: false, available: true, trial_days: 7, days_by_plan: { pro: 7, team: 14 } },
    pro_upgrade_url: 'https://cloud.engraphis.test/pro',
    team_upgrade_url: 'https://cloud.engraphis.test/team',
    pro_monthly_upgrade_url: 'https://cloud.engraphis.test/account?plan=pro&interval=monthly#billing',
    pro_annual_upgrade_url: 'https://cloud.engraphis.test/account?plan=pro&interval=annual#billing',
    team_monthly_upgrade_url: 'https://cloud.engraphis.test/account?plan=team&interval=monthly#billing',
    team_annual_upgrade_url: 'https://cloud.engraphis.test/account?plan=team&interval=annual#billing',
    account_url: 'https://cloud.engraphis.test/account',
  };
}

async function mockApi(page, options = {}) {
  const requests = [];
  requests.automationPolicies = [];
  requests.automationBootstraps = [];
  requests.syncRuns = [];
  requests.syncKeyRequests = [];
  requests.details = [];
  requests.documentImports = [];
  requests.contextSavingsQueries = [];
  requests.graphQueries = [];
  requests.libraryQueries = [];
  requests.analyticsStarts = [];
  requests.analyticsChecks = [];
  requests.visibilityChanges = [];
  const analyticsResults = Array.isArray(options.analyticsResults) ? [...options.analyticsResults] : [];
  const audit = options.audit || [];
  const receipts = options.receipts || [];
  const workspaceList = options.workspaces || [{ name: workspace, memories: memories.length }];
  const licenseState = options.license || license();
  let automationPolicy = options.automationPolicy || null;
  let documentPolls = 0;
  const memoriesFor = requestUrl => {
    const selected = requestUrl.searchParams.get('workspace') || workspace;
    return (options.memoriesByWorkspace && options.memoriesByWorkspace[selected]) || memories;
  };
  const llmStatus = options.llmStatus || {
    configured: false,
    key_set: false,
    provider: 'openai',
    model: 'gpt-4o-mini',
    extractor: 'none',
    extractor_enabled: false,
    retention_supervisor: 'none',
    default_models: {
      openai: 'gpt-4o-mini',
      anthropic: 'claude-sonnet-5-5',
      google: 'gemini-1.5-flash',
      openrouter: 'openai/gpt-4o-mini',
    },
    env_snippet: '',
  };
  await page.route('**/api/**', async route => {
    const request = route.request();
    const requestUrl = new URL(request.url());
    const path = requestUrl.pathname.replace(/^\/api/, '');
    requests.push(path);
    requests.details.push({ path, method: request.method() });
    const ok = body => route.fulfill({
      status: 200,
      contentType: 'application/json',
      body: JSON.stringify(body),
    });
    if (path === '/auth/local-session') {
      expect(request.method()).toBe('POST');
      expect(request.postData()).toBeNull();
      expect(request.headers()['x-engraphis-browser-session']).toBe('1');
      return ok({ authenticated: true, review_csrf_token: 'public-test-fixture' });
    }
    if (path === '/bootstrap') {
      return ok({
        license: licenseState,
        workspaces: workspaceList,
        stats: {
          memories: memories.length,
          total_rows: memories.length,
          workspaces: 1,
          sessions: 1,
        },
        embedder: { semantic: true },
      });
    }
    if (path === '/workspaces/visibility') {
      const body = JSON.parse(request.postData() || '{}');
      requests.visibilityChanges.push(body);
      const target = workspaceList.find(item => item.name === body.workspace);
      if (target && body.confirmed === true) target.visibility = body.visibility;
      return ok({ workspace: body.workspace, visibility: body.visibility, changed: true });
    }
    if (path === '/stats') {
      return ok({
        memories: memoriesFor(requestUrl).length,
        total_rows: memoriesFor(requestUrl).length,
        workspaces: 1,
        sessions: 1,
        by_type: { semantic: 1, procedural: 1 },
      });
    }
    if (path === '/memories') {
      requests.libraryQueries.push(Object.fromEntries(requestUrl.searchParams));
      const search = (requestUrl.searchParams.get('q') || '').toLowerCase();
      const type = requestUrl.searchParams.get('mtype');
      const matches = memoriesFor(requestUrl).filter(memory =>
        (!search || `${memory.title || ''} ${memory.content || ''}`.toLowerCase().includes(search))
        && (!type || (memory.memory_type || memory.mtype || 'semantic') === type));
      const offset = Number((requestUrl.searchParams.get('cursor') || 'page-0').replace('page-', ''));
      const limit = Number(requestUrl.searchParams.get('limit') || 200);
      const result = matches.slice(offset, offset + limit);
      return ok({ workspace: requestUrl.searchParams.get('workspace') || workspace,
        memories: result, count: result.length, total_count: matches.length,
        next_cursor: offset + limit < matches.length ? `page-${offset + limit}` : null });
    }
    if (path.startsWith('/memory/')) {
      const id = path.split('/').pop();
      return ok({ memory: memories.find(memory => memory.id === id) || null, chain: [] });
    }
    if (path === '/recall') return ok({
      workspace,
      memories: options.rawCandidates || [memories[0]],
    });
    if (path === '/why') return ok({ answer: [memories[0]], supersedes: [memories[1]] });
    if (path === '/timeline') return ok({ history: memories });
    if (path === '/answer') {
      return ok({
        query: 'Which database?',
        grounded: true,
        abstained: false,
        answer: 'Postgres 16 is the main database. [1]',
        support: 0.92,
        citations: [{
          n: 1,
          id: memories[0].id,
          title: memories[0].title,
          content: memories[0].content,
          support: 0.92,
        }],
        retrieval_preview: options.rawCandidates || memories,
      });
    }
    if (path === '/proactive') return ok({ workspace, memories });
    if (path === '/review-inbox') return ok({ workspace, items: [{ id: memories[0].id, review_state: 'pending', quarantined: false, conflict_with: null, excerpt: '' }], count: 1, has_more: false, truncated: false, count_semantics: 'returned_sample' });
    if (path === '/audit') return ok({ workspace, audit });
    if (path === '/receipts') return ok({ workspace, receipts });
    if (path === '/graph/scene') {
      requests.graphQueries.push(Object.fromEntries(requestUrl.searchParams.entries()));
      if (typeof options.deferGraphRequest === 'function') {
        await options.deferGraphRequest(requestUrl);
      }
      if (options.graphScene) return ok(options.graphScene);
      const degradedCodeOverlay = options.degradeCodeOverlay
        && requestUrl.searchParams.get('include_code') === 'true';
      const asOf = Number(requestUrl.searchParams.get('as_of'));
      const includeUnlinked = requestUrl.searchParams.get('connected_only') !== 'true';
      // Make the historical payload depend on the server's selected-day anchor. A client
      // that filters at midnight would incorrectly discard these later-in-the-day records.
      const validFrom = Number.isFinite(asOf) ? asOf - 1 : 100;
      const validTo = Number.isFinite(asOf) ? asOf - 0.5 : 200;
      return ok({
        nodes: [
          { id: 'postgres', label: 'Postgres', repo_names: ['data-stack'], topic: 'storage', valid_from: validFrom, gravity_mass: 2, visual_radius: 7, community_id: 'storage', x: -20, y: 10 },
          { id: 'engraphis', label: 'Engraphis', repo_names: ['agent-memory'], topic: 'memory', valid_from: validFrom, gravity_mass: 8, visual_radius: 13, community_id: 'memory', anchor_role: 'global', x: 20, y: -10 },
        ].concat(includeUnlinked ? [{
          id: 'unlinked', label: 'Unlinked Note', repo_names: ['agent-memory'], topic: 'memory', valid_from: validFrom, gravity_mass: 1, visual_radius: 5, community_id: 'memory',
        }] : []),
        edges: [{ from: 'engraphis', to: 'postgres', valid_from: validFrom, valid_to: validTo, rest_length: 18, spring_strength: 0.25 }],
        communities: [{ id: 'memory', mass: 9 }, { id: 'storage', mass: 2 }],
        community_bridges: [{ source_community: 'memory', target_community: 'storage', physics_strength: 0.8 }],
        meta: degradedCodeOverlay
          ? {
            algorithm_version: 'galaxy-v6',
            layout_seed: 7,
            degraded: true,
            degraded_reason: 'code_overlay_requires_repository_filter',
            requested_include_code: true,
            include_code: false,
          }
          : { algorithm_version: 'galaxy-v6', layout_seed: 7 },
        layers: [
          { layer: 'temporal', count: 15 }, { layer: 'entity', count: 26 },
          { layer: 'causal', count: 22 }, { layer: 'semantic', count: 21 }, { layer: 'code', count: 0 },
        ],
      });
    }
    if (path.startsWith('/graph/entities/') && path.endsWith('/memories')) {
      const canonicalId = path.split('/')[3];
      return ok({
        canonical_id: canonicalId,
        evidence: [{
          memory_id: memories[0].id,
          title: memories[0].title,
          excerpt: memories[0].content,
          memory_type: memories[0].memory_type,
          valid_from: 100,
        }],
        totals: { evidence: 1 },
        truncation: { evidence: false },
      });
    }
    if (path === '/health') return ok({ status: 'ok' });
    if (path === '/context-savings') {
      requests.contextSavingsQueries.push(Object.fromEntries(requestUrl.searchParams.entries()));
      return ok({
      format: 'engraphis-context-savings/1',
      scope: { workspace: 'all' },
      workspace_count: 2,
      period: { from_ts: null, to_ts: null },
      release_version: null,
      estimated: {
        eligible_receipt_count: 2,
        baseline_tokens: 4096,
        emitted_tokens: 2048,
        saved_tokens: 2048,
        savings_ratio: 0.5,
        confidence: 'high',
        by_basis: [{
          basis: 'adaptive_history',
          confidence: 'high',
          baseline_tokens: 4096,
          emitted_tokens: 2048,
          saved_tokens: 2048,
          receipt_count: 2,
        }],
        by_token_counter: [{ token_counter: 'test-counter', receipt_count: 2, saved_tokens: 2048 }],
      },
      });
    }
    if (path === '/license') return ok(licenseState);
    if (path === '/v2/cloud/allowances') {
      return ok(options.cloudAllowances || {
        connected: false,
        plan: licenseState.plan || 'local',
        access_state: licenseState.access_state || 'inactive',
        cached: false,
        checked_at: 0,
        llm: {
          available: false,
          remaining: null,
          limit: 100,
          used: null,
          resets_at: null,
          window_seconds: 86400,
          status: 'not_connected',
        },
        jev: {
          available: false,
          remaining: null,
          limit: 250,
          used: null,
          resets_at: null,
          window_seconds: 86400,
          status: 'not_connected',
        },
      });
    }
    if (path === '/auth/state') {
      return ok({
        enabled: false,
        mode: 'open',
        hosted_team: true,
        cloud_url: 'https://cloud.engraphis.test/team',
      });
    }
    if (path === '/llm/status') return ok(llmStatus);
    if (path === '/llm/test') return ok(llmStatus.key_set ? {
      ok: true,
      provider: llmStatus.provider,
      model: llmStatus.model,
    } : {
      ok: false,
      provider: llmStatus.provider,
      model: llmStatus.model,
      error: 'No API key configured. Set ENGRAPHIS_LLM_API_KEY in your .env and restart.',
    });
    if (path === '/llm/extractor') {
      const body = JSON.parse(request.postData() || '{}');
      llmStatus.extractor_enabled = Boolean(body.enabled);
      llmStatus.extractor = llmStatus.extractor_enabled ? 'llm_structured' : 'none';
      return ok({ ok: true, extractor_enabled: llmStatus.extractor_enabled, persisted: true });
    }
    if (path === '/sync/status') {
      const body = requests.syncKeyRequests.length && options.syncStatusAfterKey
        ? options.syncStatusAfterKey
        : options.syncStatus || { available: false, last: null };
      return ok(body);
    }
    if (path === '/sync/key') {
      requests.syncKeyRequests.push(JSON.parse(request.postData() || '{}'));
      return ok({
        configured: true,
        key: options.syncKey || 'A'.repeat(43),
        key_source: 'state_file',
        env_var: 'ENGRAPHIS_SYNC_E2EE_KEY',
        restart_required: false,
      });
    }
    if (path === '/sync/run') {
      requests.syncRuns.push(JSON.parse(request.postData() || '{}'));
      const summary = options.syncRun || {
        complete: true, attempted: 1, succeeded: 1, exported: 1,
        added: 0, updated: 0, errors: [],
      };
      return ok({ ok: options.syncRunOk ?? summary.complete !== false, summary });
    }
    if (path === '/analytics') {
      requests.analyticsStarts.push(requestUrl.searchParams.get('workspace'));
      if (typeof options.deferAnalyticsStart === 'function') await options.deferAnalyticsStart();
      return ok(options.analyticsStart || {
        kind: 'analytics', memory_count: 2,
        totals: { live: 2, avg_retention: 0.8, pinned: 0 },
        decay_forecast: { at_risk_7d: 0 },
      });
    }
    if (path === '/analytics/job-result') {
      requests.analyticsChecks.push(Object.fromEntries(requestUrl.searchParams));
      return ok(analyticsResults.shift() || {
        job_id: requestUrl.searchParams.get('job_id'), state: 'queued', pending: true,
      });
    }
    if (path === '/automation/bootstrap') {
      requests.automationBootstraps.push(requestUrl.searchParams.get('workspace'));
      automationPolicy = {
        ...(options.automationBootstrap || automationPolicy || {}),
        bootstrap_required: false,
      };
      return ok(automationPolicy);
    }
    if (path === '/automation') {
      if (automationPolicy) {
        if (request.method() === 'POST') {
          const body = JSON.parse(request.postData() || '{}');
          requests.automationPolicies.push(body);
          automationPolicy = {
            ...automationPolicy,
            ...body,
            ...(body.cadence_hours != null ? { cadence_minutes: body.cadence_hours * 60 } : {}),
            dream: body.dream_enabled,
          };
        }
        return ok(automationPolicy);
      }
      return route.fulfill({
        status: 402,
        contentType: 'application/json',
        body: JSON.stringify({ detail: { error: 'A hosted plan is required.' } }),
      });
    }
    return ok({});
  });
  return requests;
}

function browserErrors(page) {
  const errors = [];
  page.on('console', message => {
    if (message.type() === 'error') errors.push(message.text());
  });
  page.on('pageerror', error => errors.push(error.message));
  return errors;
}

test('release regression: a pending detail cannot change a new draft into a revision', async ({ page }) => {
  await mockApi(page);
  let releaseDetail;
  const detailGate = new Promise(resolve => { releaseDetail = resolve; });
  let detailStarted;
  const started = new Promise(resolve => { detailStarted = resolve; });
  await page.route('**/api/memory/mem_database**', async route => {
    detailStarted();
    await detailGate;
    await route.fulfill({ json: { memory: memories[0], chain: [] } }).catch(() => {});
  });
  const saved = [];
  await page.route('**/api/remember', async route => {
    saved.push(route.request().postDataJSON());
    await route.fulfill({ json: { id: 'mem_new' } });
  });
  await page.goto('/?view=library');
  await page.getByRole('option', { name: /^Database choice/ }).click();
  await started;
  await page.getByRole('button', { name: 'New memory', exact: true }).click();
  await page.locator('#editor-memory-title').fill('Independent draft');
  await page.locator('#editor-memory-content').fill('A new fact survives a stale detail response.');
  releaseDetail();
  await expect(page.locator('#editor-title')).toHaveText('New memory');
  await page.getByRole('button', { name: 'Save memory', exact: true }).click();
  await expect.poll(() => saved.length).toBe(1);
  expect(saved[0].content).toBe('A new fact survives a stale detail response.');
  await expect(page.locator('#editor-error')).toBeHidden();
});

test('release regression: delayed pin completion preserves another workspace draft', async ({ page }) => {
  await mockApi(page, { workspaces: [{ name: workspace, memories: 2 }, { name: 'other', memories: 0 }] });
  let releasePin;
  const pinGate = new Promise(resolve => { releasePin = resolve; });
  let pinStarted;
  const started = new Promise(resolve => { pinStarted = resolve; });
  let completed;
  const completion = new Promise(resolve => { completed = resolve; });
  await page.route('**/api/pin', async route => {
    pinStarted();
    await pinGate;
    await route.fulfill({ json: { ok: true } });
    completed();
  });
  await page.goto('/?view=library');
  await page.getByRole('option', { name: /^Database choice/ }).click();
  await page.getByRole('button', { name: 'Pin', exact: true }).click();
  await started;
  await expect(page.getByRole('button', { name: 'Pin', exact: true })).toBeDisabled();
  await page.getByLabel('Active workspace').selectOption('other');
  await page.getByRole('button', { name: 'New memory', exact: true }).click();
  await page.locator('#editor-memory-title').fill('Other workspace draft');
  await page.locator('#editor-memory-content').fill('Keep this draft.');
  releasePin();
  await completion;
  await expect(page.locator('#memory-editor')).toBeVisible();
  await expect(page.locator('#editor-memory-content')).toHaveValue('Keep this draft.');
  await expect(page.locator('#editor-scope-note')).toContainText('other');
});

for (const mutation of ['pin', 'approval']) {
  for (const nextAction of ['draft', 'another record']) {
    test(`release regression: ${mutation} refresh preserves a same-workspace ${nextAction}`, async ({ page }) => {
      await mockApi(page);
      await page.route('**/dashboard/review/csrf', route => route.fulfill({ json: { review_csrf_token: 'public-test-fixture' } }));
      await page.route('**/dashboard/review/approve', route => {
        expect(route.request().headers()['x-engraphis-browser-session']).toBe('1');
        expect(route.request().headers()['x-engraphis-review-csrf']).toBe('public-test-fixture');
        return route.fulfill({ json: { id: 'mem_approved' } });
      });
      let holdRefresh = false, releaseRefresh, refreshStarted;
      const gate = new Promise(resolve => { releaseRefresh = resolve; });
      const started = new Promise(resolve => { refreshStarted = resolve; });
      await page.route(/\/api\/proactive\?/, async route => {
        if (holdRefresh) { refreshStarted(); await gate; }
        await route.fallback();
      });
      try {
        await page.goto('/?view=library');
        await page.getByRole('option', { name: /^Database choice/ }).click();
        await expect(page.getByRole('button', { name: 'Pin', exact: true })).toBeVisible();
        holdRefresh = true;
        await page.getByRole('button', { name: mutation === 'pin' ? 'Pin' : 'Approve for prompt…', exact: true }).click();
        if (mutation === 'approval') {
          await answerActionDialog(page, { fields: { reason: 'Reviewed this test fixture.' } });
        }
        await started;
        if (nextAction === 'draft') {
          await page.getByRole('button', { name: 'New memory', exact: true }).click();
          await page.locator('#editor-memory-title').fill('Draft during refresh');
          await page.locator('#editor-memory-content').fill('Keep this same-workspace draft.');
        } else {
          await page.getByRole('option', { name: /^Safe rendering/ }).click();
          await expect(page.locator('#memory-detail')).toContainText('Safe rendering');
        }
        const refreshed = page.waitForResponse(response => /\/api\/proactive\?/.test(response.url()));
        releaseRefresh();
        await refreshed;
        await page.evaluate(() => new Promise(resolve => requestAnimationFrame(() => requestAnimationFrame(resolve))));
        if (nextAction === 'draft') {
          await expect(page.locator('#memory-editor')).toBeVisible();
          await expect(page.locator('#editor-memory-content')).toHaveValue('Keep this same-workspace draft.');
        } else {
          await expect(page.locator('#memory-detail')).toContainText('Safe rendering');
          await expect(page.locator('#memory-editor')).toBeHidden();
        }
      } finally {
        releaseRefresh();
      }
    });
  }
}

test('release regression: same-workspace refresh replaces an aborted graph load', async ({ page }) => {
  const errors = browserErrors(page);
  await mockApi(page);
  let releasePin, releaseGraph;
  const pinPending = new Promise(resolve => { releasePin = resolve; });
  const graphPending = new Promise(resolve => { releaseGraph = resolve; });
  let pinStarted = false, graphRequests = 0;
  await page.route('**/api/pin', async route => {
    pinStarted = true;
    await pinPending;
    await route.fulfill({ json: { ok: true } });
  });
  await page.route('**/api/graph/scene**', async route => {
    graphRequests++;
    if (graphRequests === 1) await graphPending;
    await route.fallback().catch(() => {});
  });
  try {
    await page.goto('/?view=library');
    await page.getByRole('option', { name: /^Database choice/ }).click();
    await page.getByRole('button', { name: 'Pin', exact: true }).click();
    await expect.poll(() => pinStarted).toBe(true);
    await page.locator('.nav-item[data-view="relations"]').click();
    await expect.poll(() => graphRequests).toBe(1);
    releasePin();
    await expect.poll(() => graphRequests).toBe(2);
    await expect(page.locator('#graph-count')).toContainText('entities');
    await expect(page.locator('#graph-canvas')).toHaveAttribute('aria-busy', 'false');
    await expect(page.locator('#graph-empty')).not.toContainText('Graph unavailable');
    expect(errors).toEqual([]);
  } finally {
    releasePin();
    releaseGraph();
  }
});

test('release regression: requested graph loads before slow hidden library and agenda', async ({ page }) => {
  await mockApi(page);
  let releaseHidden;
  const hiddenGate = new Promise(resolve => { releaseHidden = resolve; });
  await page.route(/\/api\/(memories|proactive)\?/, async route => {
    await hiddenGate;
    await route.fallback();
  });
  try {
    await page.goto('/?view=relations');
    await expect(page.locator('#graph-count')).toContainText('entities', { timeout: 5000 });
    await expect(page.getByRole('region', { name: 'Explore project connections' })).toBeVisible();
    await expect(page.locator('#connection-status')).toContainText('connected');
  } finally {
    releaseHidden();
  }
});

test('release regression: import polling recovers the same job and reports stay paged', async ({ page }) => {
  await mockApi(page);
  await page.route('**/dashboard/review/csrf', route => route.fulfill({ json: { review_csrf_token: 'review-fixture' } }));
  const files = Array.from({ length: 1500 }, (_, i) => ({
    path: `note-${i}.md`, status: i % 2 ? 'skip' : 'import',
  }));
  let runs = 0, polls = 0;
  await page.route('**/api/workspaces/import-documents/**', async route => {
    const path = new URL(route.request().url()).pathname;
    if (path.endsWith('/formats')) return route.fulfill({ json: { extensions: ['md'] } });
    if (path.endsWith('/sources')) return route.fulfill({ json: { sources: [] } });
    if (path.endsWith('/preview')) return route.fulfill({ json: { review_token: 'bound-preview', files, counts: { import: 750, skip: 750 } } });
    if (path.endsWith('/run')) {
      runs++;
      return route.fulfill({ json: { job_id: 'job_review', state: 'running', files } });
    }
    if (path.endsWith('/jobs/job_review')) {
      polls++;
      if (polls === 1) return route.fulfill({ status: 503, json: { error: 'temporary progress failure' } });
      return route.fulfill({ json: { job_id: 'job_review', state: 'complete', files } });
    }
    return route.fallback();
  });
  await page.goto('/?view=library');
  await page.locator('#import-menu-button').click();
  await page.locator('#obsidian-import-button').click();
  await page.locator('#obsidian-vault-label').fill('Release fixture');
  await page.locator('#obsidian-import-files').setInputFiles({
    name: 'note.md', mimeType: 'text/markdown', buffer: Buffer.from('A local fixture fact.'),
  });
  await page.locator('#obsidian-scope').selectOption('session');
  await page.getByRole('button', { name: 'Preview import', exact: true }).click();
  await expect(page.locator('#obsidian-import-progress')).toHaveText('Session scope requires a session ID.');
  await expect(page.locator('#obsidian-session')).toBeFocused();
  await page.locator('#obsidian-scope').selectOption('workspace');
  await page.getByRole('button', { name: 'Preview import', exact: true }).click();
  await expect(page.locator('#obsidian-report-count')).toHaveText('1–100 of 1500 files');
  await expect(page.locator('#obsidian-import-report li')).toHaveCount(100);
  await page.getByRole('button', { name: 'Next report page' }).click();
  await expect(page.locator('#obsidian-report-count')).toHaveText('101–200 of 1500 files');
  await page.locator('#obsidian-report-filter').selectOption('skip');
  await expect(page.locator('#obsidian-report-count')).toHaveText('1–100 of 750 files');
  await page.locator('#obsidian-confirmed').check();
  await page.getByRole('button', { name: 'Import documents', exact: true }).click();
  await expect(page.getByRole('button', { name: 'Retry progress' })).toBeVisible();
  await expect(page.getByRole('button', { name: 'Import documents', exact: true })).toBeDisabled();
  await page.getByRole('button', { name: 'Retry progress' }).click();
  await expect(page.getByRole('button', { name: 'Preview import', exact: true })).toBeEnabled();
  await expect(page.getByRole('button', { name: 'Retry progress' })).toBeHidden();
  expect(runs).toBe(1);
  expect(polls).toBe(2);
  await expect(page.locator('#obsidian-import-report li')).toHaveCount(100);
});

async function openProcessingSettings(page) {
  await page.goto('/?view=manage');
  await page.locator('#manage-settings-tab').click();
}

async function revealAdvancedGraphControls(page) {
  const advanced = page.locator('#graph-advanced');
  if (!await advanced.evaluate(element => element.open)) {
    await advanced.locator(':scope > summary').click();
  }
}

test('A processing-controls link opens the named authorized workspace without enabling it', async ({ page }) => {
  const selected = 'second workspace & review';
  const requests = await mockApi(page, { workspaces: [
    { name: workspace, memories: 20 }, { name: selected, memories: 1 },
  ] });
  await page.route('**/api/managed-processing**', route => route.fulfill({
    json: { enabled: false, confirmation_required: true },
  }));
  await page.goto(`/?view=manage&tab=settings&workspace=${encodeURIComponent(selected)}`);
  await expect(page.locator('#workspace-select')).toHaveValue(selected);
  await expect(page.locator('#manage-settings-tab')).toHaveAttribute('aria-selected', 'true');
  await expect(page.locator('#managed-processing-status')).toContainText(`Managed processing is off for ${selected}.`);
  await expect(page.locator('#managed-processing-approval')).not.toBeChecked();
  await expect(page.locator('#managed-processing-enable')).toBeDisabled();
  expect(requests.details.filter(item => item.method === 'POST')).toEqual([]);

  // An unknown name from a URL cannot select an unauthorized workspace.
  await page.goto('/?view=manage&tab=settings&workspace=not-permitted');
  await expect(page.locator('#workspace-select')).not.toHaveValue('not-permitted');
  await expect(page.locator('#managed-processing-enable')).toBeDisabled();
});

test('Portal deep links open only allowlisted local Manage tabs', async ({ page }) => {
  await mockApi(page);
  for (const tab of ['sync', 'analytics']) {
    await page.goto(`/?view=manage&tab=${tab}`);
    await expect(page.locator(`#manage-${tab}-tab`)).toHaveAttribute('aria-selected', 'true');
    await expect(page.locator(`#manage-${tab}-panel`)).toHaveClass(/active/);
  }
  await page.goto('/?view=manage&tab=not-a-panel');
  await expect(page.locator('#manage-workspaces-tab')).toHaveAttribute('aria-selected', 'true');
});

test('Pending Analytics checks the same job and shows a completed result', async ({ page }) => {
  const requests = await mockApi(page, {
    analyticsStart: { job_id: 'job_existing', state: 'queued', pending: true },
    analyticsResults: [
      { job_id: 'job_existing', state: 'running', pending: true },
      { job_id: 'job_existing', state: 'succeeded', pending: false, result: {
        kind: 'analytics', memory_count: 1,
        totals: { live: 1, avg_retention: 0.82, pinned: 0 },
        decay_forecast: { at_risk_7d: 0 },
      } },
    ],
  });
  await page.goto('/?view=manage&tab=analytics');
  const result = page.locator('#analytics-result');
  await expect(result).toContainText('Analytics is processing');
  await expect(result).not.toContainText('Analytics result');
  expect(requests.analyticsStarts).toEqual([workspace]);

  await result.getByRole('button', { name: 'Refresh result' }).click();
  await expect(result).toContainText('The Cloud job is running');
  await page.getByRole('tab', { name: 'Preferences' }).click();
  await page.getByRole('tab', { name: 'Analytics' }).click();
  await expect(result).toContainText('Live memories1');
  await expect(result).toContainText('Average retention82%');
  expect(requests.analyticsStarts).toEqual([workspace]);
  expect(requests.analyticsChecks).toEqual([
    { workspace, job_id: 'job_existing' },
    { workspace, job_id: 'job_existing' },
  ]);

  await result.getByRole('button', { name: 'Run fresh analysis' }).click();
  await expect(result).toContainText('Analytics is processing');
  expect(requests.analyticsStarts).toEqual([workspace, workspace]);
});

test('Opening Analytics twice while its first request runs submits only once', async ({ page }) => {
  let release;
  const waitForRelease = new Promise(resolve => { release = resolve; });
  const requests = await mockApi(page, {
    analyticsStart: { job_id: 'job_slow', state: 'queued', pending: true },
    deferAnalyticsStart: () => waitForRelease,
  });
  await page.goto('/?view=manage&tab=analytics');
  await expect(page.locator('#analytics-result')).toContainText('Checking analytics availability');
  await expect.poll(() => requests.analyticsStarts.length).toBe(1);
  await page.getByRole('tab', { name: 'Analytics' }).click();
  expect(requests.analyticsStarts).toEqual([workspace]);
  release();
  await expect(page.locator('#analytics-result')).toContainText('Analytics is processing');
});

test('Changing workspaces while Analytics starts retains its original job', async ({ page }) => {
  const second = 'another-workspace';
  let release;
  const waitForRelease = new Promise(resolve => { release = resolve; });
  const requests = await mockApi(page, {
    workspaces: [{ name: workspace, memories: 2 }, { name: second, memories: 1 }],
    analyticsStart: { job_id: 'job_before_switch', state: 'queued', pending: true },
    deferAnalyticsStart: () => waitForRelease,
  });
  await page.goto('/?view=manage&tab=analytics');
  await expect.poll(() => requests.analyticsStarts.length).toBe(1);
  await page.getByRole('tab', { name: 'Workspaces' }).click();
  await page.locator('#workspace-select').selectOption(second);
  await expect(page.locator('#workspace-select')).toHaveValue(second);
  await page.locator('#workspace-select').selectOption(workspace);
  await expect(page.locator('#workspace-select')).toHaveValue(workspace);
  release();
  await page.getByRole('tab', { name: 'Analytics' }).click();
  await expect(page.locator('#analytics-result')).toContainText('Refresh result');
  expect(requests.analyticsStarts).toEqual([workspace]);
});

test('An unconfirmed Analytics start requires an explicit new run', async ({ page }) => {
  await mockApi(page);
  let starts = 0;
  await page.route(/\/api\/analytics\?/, route => {
    starts += 1;
    return route.fulfill({
      status: 503,
      contentType: 'application/json',
      body: JSON.stringify({ detail: { error: 'Cloud connection was interrupted.' } }),
    });
  });
  await page.goto('/?view=manage&tab=analytics');
  const result = page.locator('#analytics-result');
  await expect(result).toContainText('Analytics request unconfirmed');
  await expect(result).toContainText('Starting a fresh analysis creates another run');
  expect(starts).toBe(1);

  await page.getByRole('tab', { name: 'Preferences' }).click();
  await page.getByRole('tab', { name: 'Analytics' }).click();
  await expect(result).toContainText('Analytics request unconfirmed');
  expect(starts).toBe(1);
  await result.getByRole('button', { name: 'Run fresh analysis' }).click();
  await expect.poll(() => starts).toBe(2);
});

test('An empty Analytics result asks for an eligible memory', async ({ page }) => {
  await mockApi(page, {
    analyticsStart: {
      kind: 'analytics', memory_count: 0,
      totals: { live: 0, avg_retention: 0, pinned: 0 },
      decay_forecast: { at_risk_7d: 0 },
    },
  });
  await page.goto('/?view=manage&tab=analytics');
  const result = page.locator('#analytics-result');
  await expect(result).toContainText('Analytics has no eligible memories');
  await expect(result).toContainText('Add a workspace memory');
  await expect(result).not.toContainText('Analytics result');
});

test('A stale Analytics result shows the newer snapshot warning', async ({ page }) => {
  await mockApi(page, {
    analyticsStart: {
      kind: 'analytics', state: 'stale', memory_count: 2,
      totals: { live: 2, avg_retention: 0.8, pinned: 0 },
      decay_forecast: { at_risk_7d: 0 },
    },
  });
  await page.goto('/?view=manage&tab=analytics');
  const result = page.locator('#analytics-result');
  await expect(result).toContainText('Analytics result');
  await expect(result).toContainText('A newer workspace snapshot exists. Run a fresh analysis to see current data.');
});

test('Managed processing stays off until explicit approval receives a backend acknowledgement', async ({ page }) => {
  await mockApi(page);
  let releaseApproval;
  const writes = [];
  await page.route('**/api/managed-processing**', async route => {
    if (route.request().method() === 'POST') {
      writes.push(route.request().postDataJSON());
      await new Promise(resolve => { releaseApproval = resolve; });
      return route.fulfill({ json: { enabled: true, remote_revision: 1, remote_sync_pending: false } });
    }
    return route.fulfill({ json: { enabled: false, confirmation_required: true, operator_disabled: false } });
  });
  await openProcessingSettings(page);
  await expect(page.locator('#managed-processing-status')).toContainText('Managed processing is off');
  await expect(page.locator('#managed-processing-enable')).toBeDisabled();
  expect(writes).toEqual([]);
  await page.locator('#managed-processing-approval').check();
  await page.locator('#managed-processing-enable').click();
  await expect.poll(() => writes.length).toBe(1);
  expect(writes[0]).toEqual({ workspace, enabled: true, confirmed: true });
  await expect(page.locator('#managed-processing-status')).toHaveText('Requesting workspace approval…');
  await page.locator('#managed-processing-approval').uncheck();
  await page.locator('#managed-processing-approval').check();
  await expect(page.locator('#managed-processing-enable')).toBeDisabled();
  await expect(page.locator('#managed-processing-disable')).toBeDisabled();
  releaseApproval();
  await expect(page.locator('#managed-processing-status')).toHaveText(`Managed processing is enabled for ${workspace}.`);
  await expect(page.locator('#managed-processing-approval')).not.toBeChecked();
});

test('Managed processing opt-out remains visibly pending until its retry is acknowledged', async ({ page }) => {
  await mockApi(page);
  const writes = [];
  await page.route('**/api/managed-processing**', route => {
    if (route.request().method() === 'POST') {
      writes.push(route.request().postDataJSON());
      return route.fulfill({ json: { enabled: false, remote_sync_pending: writes.length === 1, remote_revision: 2 } });
    }
    return route.fulfill({ json: { enabled: true, remote_sync_pending: false } });
  });
  await openProcessingSettings(page);
  await page.locator('#managed-processing-disable').click();
  await expect(page.locator('#managed-processing-status')).toContainText('Uploads are paused locally. Cloud confirmation is pending');
  await expect(page.locator('#managed-processing-disable')).toBeEnabled();
  await page.locator('#managed-processing-disable').click();
  await expect(page.locator('#managed-processing-status')).toContainText('Managed processing is off');
  expect(writes).toEqual([{ workspace, enabled: false, confirmed: false }, { workspace, enabled: false, confirmed: false }]);
});

test('Managed processing ignores a previous workspace policy that arrives late', async ({ page }) => {
  const next = 'processing-next';
  await mockApi(page, { workspaces: [{ name: workspace, memories: 2 }, { name: next, memories: 1 }] });
  let releasePrevious;
  let previousDelivered = false;
  await page.route('**/api/managed-processing**', async route => {
    const selected = new URL(route.request().url()).searchParams.get('workspace');
    if (selected === workspace) {
      await new Promise(resolve => { releasePrevious = resolve; });
      await route.fulfill({ json: { enabled: true } }).catch(() => {});
      previousDelivered = true;
      return;
    }
    return route.fulfill({ json: { enabled: false, confirmation_required: true } });
  });
  await openProcessingSettings(page);
  await expect.poll(() => typeof releasePrevious).toBe('function');
  await page.locator('#workspace-select').selectOption(next);
  await expect(page.locator('#managed-processing-status')).toContainText(`Managed processing is off for ${next}.`);
  releasePrevious();
  await expect.poll(() => previousDelivered).toBe(true);
  await expect(page.locator('#managed-processing-status')).toContainText(`Managed processing is off for ${next}.`);
  await expect(page.locator('#managed-processing-approval')).not.toBeChecked();
});

test('Managed processing reload recovers from an unknown write outcome without silently retrying', async ({ page }) => {
  await mockApi(page);
  let writes = 0;
  let reads = 0;
  await page.route('**/api/managed-processing**', route => {
    if (route.request().method() === 'POST') {
      writes += 1;
      return route.fulfill({ status: 503, json: { detail: 'Cloud acknowledgement unavailable' } });
    }
    reads += 1;
    return route.fulfill({ json: { enabled: false, confirmation_required: true } });
  });
  await openProcessingSettings(page);
  await page.locator('#managed-processing-approval').check();
  await page.locator('#managed-processing-enable').click();
  await expect(page.locator('#managed-processing-status')).toContainText('Reload the policy to verify the outcome');
  await expect(page.locator('#managed-processing-enable')).toBeDisabled();
  await page.locator('#managed-processing-reload').click();
  await expect(page.locator('#managed-processing-status')).toContainText('Managed processing is off');
  expect(writes).toBe(1);
  expect(reads).toBe(2);
});

test('Library searches beyond its first page and keeps server-side type filters while paging', async ({ page }) => {
  const large = Array.from({ length: 1201 }, (_, index) => ({
    id: `mem_page_${index}`, title: `Project decision ${index}`,
    content: index === 1200 ? 'The oldest unique migration decision' : `Decision ${index}`,
    memory_type: index % 2 ? 'procedural' : 'semantic',
  }));
  const requests = await mockApi(page, { memoriesByWorkspace: { [workspace]: large } });
  await page.goto('/?view=library');
  await expect(page.locator('#library-list [role="option"]')).toHaveCount(100);
  await expect(page.locator('#library-count')).toHaveText('1–100 of 1,201 memories');
  await page.locator('#library-next').click();
  await expect(page.locator('#library-count')).toHaveText('101–200 of 1,201 memories');
  await expect(page.locator('#library-list')).toContainText('Project decision 100');
  await page.locator('#library-previous').click();
  await expect(page.locator('#library-count')).toHaveText('1–100 of 1,201 memories');
  await page.locator('#library-filter').fill('oldest unique');
  await expect(page.locator('#library-count')).toHaveText('1 memory');
  await expect(page.locator('#library-list')).toContainText('Project decision 1200');
  await page.locator('#library-filter').fill('');
  await page.locator('#library-type').selectOption('procedural');
  await expect(page.locator('#library-count')).toHaveText('1–100 of 600 memories');
  await page.locator('#library-next').click();
  await expect(page.locator('#library-count')).toHaveText('101–200 of 600 memories');
  expect(requests.libraryQueries.at(-1).mtype).toBe('procedural');
  expect(requests.libraryQueries.at(-1).cursor).toBe('page-100');
});

test('Library ignores a superseded server search even when it finishes last', async ({ page }) => {
  await mockApi(page);
  let releaseSlow;
  let delivered = false;
  await page.route('**/api/memories?**', async route => {
    const search = new URL(route.request().url()).searchParams.get('q');
    if (search !== 'slow') return route.fallback();
    await new Promise(resolve => { releaseSlow = resolve; });
    await route.fulfill({ json: { memories: [memories[0]], total_count: 1, next_cursor: null } }).catch(() => {});
    delivered = true;
  });
  await page.goto('/?view=library');
  await page.locator('#library-filter').fill('slow');
  await expect.poll(() => typeof releaseSlow).toBe('function');
  await page.locator('#library-filter').fill('safe');
  await expect(page.locator('#library-list')).toContainText('Safe rendering');
  releaseSlow();
  await expect.poll(() => delivered).toBe(true);
  await expect(page.locator('#library-list')).not.toContainText('Database choice');
  await expect(page.locator('#library-list')).toContainText('Safe rendering');
});

test('Library restarts a stale page without dropping its search', async ({ page }) => {
  const large = Array.from({ length: 120 }, (_, index) => ({
    id: `mem_stale_${index}`, title: `Scoped decision ${index}`, content: 'Keep this query',
  }));
  await mockApi(page, { memoriesByWorkspace: { [workspace]: large } });
  await page.route('**/api/memories?**', route => {
    if (!new URL(route.request().url()).searchParams.has('cursor')) return route.fallback();
    return route.fulfill({ status: 409, contentType: 'application/json',
      body: JSON.stringify({ detail: { code: 'cursor_stale', error: 'Memory changed' } }) });
  });
  await page.goto('/?view=library');
  await page.locator('#library-filter').fill('Keep this query');
  await expect(page.locator('#library-next')).toBeEnabled();
  await page.locator('#library-next').click();
  await expect(page.locator('#notice-banner')).toContainText('Showing the first page');
  await expect(page.locator('#library-count')).toHaveText('1–100 of 120 memories');
  await expect(page.locator('#library-filter')).toHaveValue('Keep this query');
  await expect(page.locator('#library-previous')).toBeDisabled();
});

test('Ask shows candidates from the grounded response without a second recall request', async ({ page }) => {
  await mockApi(page);
  await page.goto('/?view=ask');
  await page.locator('#ask-input').fill('Which database?');
  await page.getByRole('button', { name: 'Grounded answer', exact: true }).click();
  await expect(page.locator('#answer-panel')).toContainText('Postgres 16 is the main database. [1]');
  await expect(page.locator('#retrieval-list')).toContainText('Postgres 16 is the main database.');
  await expect(page.locator('#ask-status')).toHaveText('Answer ready · Preview ready.');
  expect(await page.evaluate(() => performance.getEntriesByType('resource')
    .filter(entry => new URL(entry.name).pathname.endsWith('/api/recall')).length)).toBe(0);
});

test('First-run guidance opens workspace creation and the first memory editor', async ({ page }) => {
  await mockApi(page, { workspaces: [] });
  await page.goto('/');
  await expect(page.locator('#first-memory-add')).toHaveText('Create your first workspace');
  await page.locator('#first-memory-add').click();
  await expect(page.locator('#new-workspace-name')).toBeFocused();
  await page.unroute('**/api/**');
  await mockApi(page, { memoriesByWorkspace: { [workspace]: [] }, workspaces: [{ name: workspace, memories: 0 }] });
  await page.goto('/?view=today');
  await expect(page.locator('#first-memory-add')).toHaveText('Add your first memory');
  await page.locator('#first-memory-add').click();
  await expect(page.locator('#editor-memory-title')).toBeFocused();
});

test('Ledger is live, safe, lazy, accessible, and responsive', async ({ page }) => {
  const errors = browserErrors(page);
  const assetRequests = [];
  await page.addInitScript(() => {
    window.__ledgerCspViolations = [];
    document.addEventListener('securitypolicyviolation', event => {
      window.__ledgerCspViolations.push({
        directive: event.violatedDirective,
        blocked: event.blockedURI,
      });
    });
  });
  page.on('request', request => {
    const pathname = new URL(request.url()).pathname;
    if (/\/v2-assets\/(?:vendor\/(?:d3|force-graph)\.min\.js|engraphis-graph\.js)$/.test(pathname)) {
      assetRequests.push(pathname);
    }
  });
  const requests = await mockApi(page);
  const response = await page.goto('/');

  expect(response.headers()['content-security-policy']).not.toContain("'unsafe-inline'");
  await expect(page.getByRole('heading', { name: `Home for ${workspace}` })).toBeVisible();
  await expect(page.locator('#context-savings-summary')).toHaveCount(0);
  await expect(page.locator('#context-savings-persistent')).not.toBeVisible();
  expect(requests.contextSavingsQueries).toEqual([]);
  await expect(page.locator('#decision-list').getByText('Source review pending'))
    .toBeVisible();
  await expect(page.locator('#decision-list')).not.toContainText('Postgres 16 is the main database.');
  await expect(page.locator('#proactive-list').getByText(/<img src=x onerror=/)).toBeVisible();
  expect(await page.evaluate(() => window.__ledgerXss)).toBeUndefined();
  expect(requests).not.toContain('/graph/scene');
  expect(assetRequests).toEqual([]);

  await page.getByRole('button', { name: 'Settings' }).click();
  await expect(page.locator('#context-savings-persistent')).toBeVisible();
  await expect(page.locator('#context-savings-persistent-value')).toHaveText('2,048');
  await expect(page.locator('#context-savings-persistent-rate')).toHaveText('50.0% estimated reduction');
  expect(requests.contextSavingsQueries.every(query => !Object.hasOwn(query, 'workspace'))).toBe(true);

  await page.locator('.nav-item[data-view="relations"]').click();
  await revealAdvancedGraphControls(page);
  await expect(page.locator('#graph-count')).toContainText('3 entities · 1 relations');
  expect(requests).toContain('/graph/scene');
  expect(assetRequests).toEqual([
    '/v2-assets/vendor/d3.min.js',
    '/v2-assets/vendor/force-graph.min.js',
    '/v2-assets/engraphis-graph.js',
  ]);

  await page.getByRole('button', { name: /^Ask/ }).click();
  await page.getByRole('textbox', { name: 'Question' }).fill('Which database?');
  await page.getByRole('button', { name: 'Grounded answer', exact: true }).click();
  await expect(page.locator('#answer-panel').getByText('Postgres 16 is the main database. [1]'))
    .toBeVisible();

  await page.getByRole('button', { name: 'Library' }).click();
  await page.getByRole('searchbox', { name: 'Search' }).fill('safe');
  await expect(page.getByRole('heading', { name: 'Safe rendering' })).toBeVisible();
  await expect(page.getByRole('heading', { name: 'Database choice' })).toBeHidden();

  await page.setViewportSize({ width: 375, height: 812 });
  await expect(page.getByRole('button', { name: 'Settings' })).toBeVisible();
  await expect(page.locator('#workspace-select')).toBeVisible();
  await expect(page.locator('#sidebar-options')).not.toHaveAttribute('open');
  await expect(page.locator('#sidebar-pro-cta')).not.toBeVisible();
  await page.locator('#sidebar-options > summary').focus();
  await page.keyboard.press('Enter');
  await expect(page.locator('#sidebar-pro-cta')).toBeVisible();
  expect(await page.evaluate(() => document.documentElement.scrollWidth <= innerWidth)).toBe(true);

  const accessibility = await new AxeBuilder({ page }).analyze();
  expect(accessibility.violations).toEqual([]);
  expect(await page.evaluate(() => window.__ledgerCspViolations)).toEqual([]);
  expect(errors).toEqual([]);
});

test('Ledger retries a failed lazy graph load and opens search evidence by keyboard', async ({ page }) => {
  await mockApi(page);
  let d3Attempts = 0;
  await page.route('**/v2-assets/vendor/d3.min.js*', async route => {
    d3Attempts += 1;
    if (d3Attempts === 1) return route.abort('failed');
    return route.fallback();
  });
  await page.goto('/');

  await page.locator('.nav-item[data-view="relations"]').click();
  await revealAdvancedGraphControls(page);
  await expect(page.locator('#graph-empty')).toContainText('Graph unavailable');
  await page.getByRole('button', { name: 'Reload data' }).click();
  await expect(page.locator('#graph-count')).toContainText('3 entities · 1 relations');
  expect(d3Attempts).toBe(2);

  await page.locator('#graph-search').fill('Engraphis');
  const result = page.locator('#graph-search-results button').filter({ hasText: 'Engraphis' });
  await result.focus();
  await page.keyboard.press('Enter');
  const dialog = page.locator('#graph-connections-dialog');
  await expect(dialog).toBeVisible();
  await expect(dialog.locator('#graph-connections-list')).toContainText('Postgres');
  const connection = dialog.locator('.graph-connection-row').filter({ hasText: 'Postgres' })
    .getByRole('button', { name: 'Memories' });
  await connection.focus();
  await page.keyboard.press('Enter');
  await expect(dialog.locator('#graph-connection-memory-list')).toContainText('Database choice');
});

test('Ledger enters Every node from a loaded overview without losing its scope', async ({ page }) => {
  const allAssetRequests = [];
  page.on('request', request => {
    const pathname = new URL(request.url()).pathname;
    if (pathname.endsWith('/v2-assets/engraphis-graph-every.js')) allAssetRequests.push(request.url());
  });
  const requests = await mockApi(page);
  await page.goto('/');
  await page.locator('.nav-item[data-view="relations"]').click();
  await revealAdvancedGraphControls(page);
  await expect(page.locator('#graph-count')).toContainText('entities');
  await expect(page.locator('.graph-spacetime-overlay')).toHaveCount(1);
  expect(allAssetRequests).toEqual([]);

  await page.locator('#graph-show-unlinked').click();
  await expect(page.locator('#graph-show-unlinked')).toHaveAttribute('aria-pressed', 'false');
  await page.locator('#graph-repo-filter').fill('agent-memory');
  await page.getByRole('tab', { name: 'Time' }).click();
  await page.locator('#graph-as-of').fill('2026-08-14');
  await page.getByRole('tab', { name: 'Explore' }).click();
  await page.locator('[data-graph-layer="code"]').click();
  await page.locator('[data-graph-preset-choice="every"]').click();

  await expect(page.locator('[data-graph-preset-choice="every"]')).toHaveAttribute('aria-pressed', 'true');
  await expect(page.locator('#graph-mode')).toContainText('All nodes');
  await expect(page.locator('#graph-repo-filter')).toHaveAttribute('placeholder', 'Filter by exact repository name…');
  await expect(page.locator('#graph-show-unlinked')).toBeEnabled();
  await expect(page.locator('#graph-depth')).toBeDisabled();
  await expect(page.locator('#graph-depth')).toHaveAttribute('title', 'Not yet available in the Every-node view.');
  await expect(page.locator('#graph-flow')).toBeEnabled();
  await expect(page.locator('[data-graph-layer="code"]')).toBeEnabled();
  await expect(page.locator('#graph-canvas')).toHaveAttribute('aria-busy', 'false');
  await expect(page.locator('.graph-spacetime-overlay')).toHaveCount(0);
  expect(allAssetRequests).toHaveLength(1);
  const allQuery = requests.graphQueries.find(item => item.presentation === 'all');
  expect(allQuery).toBeTruthy();
  expect(allQuery.repo).toBe('agent-memory');
  expect(allQuery.include_code).toBe('true');
  expect(allQuery.as_of).toBe(String(Date.parse('2026-08-14T23:59:59.999Z') / 1000));
  await expect(page.locator('#graph-count')).toContainText('3 entities');
  await page.locator('[data-graph-preset-choice="compact"]').click();
  await expect(page.locator('[data-graph-preset-choice="compact"]')).toHaveAttribute('aria-pressed', 'true');
  await page.locator('#graph-flow').click();
  await expect(page.locator('#graph-flow')).toHaveAttribute('aria-checked', 'false');
  await page.locator('#graph-flow').click();
  await page.locator('#graph-repel').fill('82');
  await page.locator('#graph-link').fill('34');
  await page.locator('#graph-gravity').fill('27');
  await expect(page.locator('#graph-repel-output')).toHaveText('82');
  await expect(page.locator('#graph-link-output')).toHaveText('34');
  await expect(page.locator('#graph-gravity-output')).toHaveText('27');
  await page.getByRole('tab', { name: 'Analyse' }).click();
  // Minimum links applies to linked entities; the Unlinked nodes switch alone decides the
  // isolated ones, in the Every-node view exactly as in the overview.
  await page.locator('#graph-min-degree').fill('2');
  await expect(page.locator('#graph-count')).toContainText('1 visible of 3 entities');
  await page.locator('#graph-min-degree').fill('1');
  await expect(page.locator('#graph-count')).not.toContainText('visible of');
  await expect(page.locator('#graph-count')).toContainText('3 entities');
  await page.getByRole('tab', { name: 'Explore' }).click();
  const persistedInAllMode = await page.evaluate(() => JSON.parse(
    localStorage.getItem('engraphis-ledger-graph-preferences-v1') || '{}',
  ));
  expect(persistedInAllMode.showUnlinked).toBe(true);
  expect(persistedInAllMode.layers.code).toBe(true);
  expect(persistedInAllMode.includeCode).toBe(true);
  expect(persistedInAllMode.flow).toBe(true);
  const allAccessibility = await new AxeBuilder({ page }).analyze();
  expect(allAccessibility.violations).toEqual([]);

  await page.locator('[data-graph-preset-choice="every"]').click();
  await expect(page.locator('[data-graph-preset-choice="every"]')).toHaveAttribute('aria-pressed', 'false');
  await expect(page.locator('#graph-repo-filter')).toHaveAttribute('placeholder', 'Filter to a repository or topic…');
  await expect(page.locator('#graph-show-unlinked')).toBeEnabled();
  await expect(page.locator('#graph-show-unlinked')).toHaveAttribute('aria-pressed', 'false');
  await expect(page.locator('#graph-depth')).toBeEnabled();
  await expect(page.locator('#graph-flow')).toHaveAttribute('aria-checked', 'true');
  await expect(page.locator('[data-graph-layer="code"]')).toHaveAttribute('aria-pressed', 'true');
  await expect(page.locator('.graph-spacetime-overlay')).toHaveCount(1);
  expect(allAssetRequests).toHaveLength(1);
});

test('Ledger keeps authored Galaxy coordinates on the orbit renderer in Every-node view', async ({ page }) => {
  await mockApi(page, {
    graphScene: {
      nodes: [
        {
          id: 'black-hole', label: 'Black hole', gravity_mass: 64, visual_radius: 9,
          community_id: 'core', anchor_role: 'global', system_anchor_id: 'black-hole',
          orbit_tier: 0, galactic_radius: 0, x: 0, y: 0,
        },
        {
          id: 'star', label: 'Star', gravity_mass: 12, visual_radius: 7,
          community_id: 'star-system', anchor_role: 'community', system_anchor_id: 'star',
          orbit_tier: 0, galactic_radius: 80, galactic_target_radius: 80, x: 80, y: 0,
        },
        {
          id: 'planet', label: 'Planet', gravity_mass: 1, visual_radius: 3,
          community_id: 'star-system', anchor_role: 'member', system_anchor_id: 'star',
          orbit_tier: 1, galactic_radius: 80, x: 95, y: 0,
        },
      ],
      edges: [
        { from: 'black-hole', to: 'star', rest_length: 80, spring_strength: 0 },
        { from: 'star', to: 'planet', rest_length: 15, spring_strength: 0 },
      ],
      communities: [{ id: 'core', mass: 64 }, { id: 'star-system', mass: 13 }],
      community_bridges: [],
      meta: { algorithm_version: 'galaxy-v6', layout_seed: 17, total_nodes: 3 },
    },
  });
  await page.goto('/');
  await page.locator('.nav-item[data-view="relations"]').click();
  await revealAdvancedGraphControls(page);
  await expect(page.locator('#graph-count')).toContainText('3 entities');

  await page.locator('[data-graph-preset-choice="every"]').click();
  await expect(page.locator('#graph-canvas')).toHaveAttribute('aria-busy', 'false');
  // Authored Galaxy scenes intentionally stay on the quality/orbit renderer; the dedicated
  // Every-node WebGL canvas is reserved for non-Galaxy complete scenes.
  await expect(page.locator('.engraphis-all-canvas')).toHaveCount(0);
  await expect(page.locator('.graph-spacetime-overlay')).toHaveCount(1);
  await page.locator('[data-graph-preset-choice="compact"]').click();
  await page.evaluate(() => {
    const create = window.EngraphisGraph.create;
    window.__reloadedGraphPresets = [];
    window.EngraphisGraph.create = function(...args) {
      const api = create.apply(this, args);
      const setPreset = api.setPreset;
      api.setPreset = function(preset) {
        window.__reloadedGraphPresets.push(preset);
        return setPreset.call(this, preset);
      };
      return api;
    };
  });
  await page.getByRole('button', { name: 'Reload data', exact: true }).click();
  await expect(page.locator('#graph-canvas')).toHaveAttribute('aria-busy', 'false');
  await expect.poll(() => page.evaluate(() => window.__reloadedGraphPresets)).toContain('compact');
  expect(await page.evaluate(() => window.__reloadedGraphPresets)).not.toContain('galaxy');
  await expect(page.locator('[data-graph-preset-choice="compact"]')).toHaveAttribute('aria-pressed', 'true');
});

test('Ledger keeps the committed Every-node renderer visible when a superseded load resolves', async ({ page }) => {
  let releaseFirstScene;
  let deferredAllScenes = 0;
  await mockApi(page, {
    deferGraphRequest: async requestUrl => {
      if (requestUrl.searchParams.get('presentation') !== 'all') return;
      deferredAllScenes += 1;
      if (deferredAllScenes !== 1) return;
      await new Promise(resolve => {
        releaseFirstScene = resolve;
      });
    },
  });
  await page.goto('/');
  await page.locator('.nav-item[data-view="relations"]').click();
  await revealAdvancedGraphControls(page);
  await page.locator('[data-graph-preset-choice="every"]').click();
  await expect(page.locator('#graph-canvas')).toHaveAttribute('aria-busy', 'true');
  await expect.poll(() => deferredAllScenes).toBe(1);

  const supersedingLoad = page.waitForRequest(request => {
    const url = new URL(request.url());
    return url.pathname === '/api/graph/scene'
      && url.searchParams.get('presentation') === 'all'
      && url.searchParams.get('repo') === 'agent-memory';
  });
  await page.locator('#graph-repo-filter').fill('agent-memory');
  await supersedingLoad;
  releaseFirstScene();

  await expect(page.locator('#graph-canvas')).toHaveAttribute('aria-busy', 'false');
  await expect(page.locator('#graph-count')).toContainText('All nodes · LOD');
  await expect(page.locator('#graph-count')).toContainText('3 entities · 1 relations');
  await expect(page.locator('#graph-empty')).toBeHidden();
});

test('Ledger cache-busts a graph renderer that fetched but did not register', async ({ page }) => {
  await mockApi(page);
  const rendererRequests = [];
  await page.route('**/v2-assets/engraphis-graph.js*', async route => {
    rendererRequests.push(route.request().url());
    if (rendererRequests.length === 1) {
      // A valid 200 response that never defines EngraphisGraph models a stale cached asset that
      // fetched successfully but failed while executing. `onerror` cannot detect this case.
      return route.fulfill({
        status: 200,
        contentType: 'application/javascript',
        body: 'window.__nonRegisteringGraphAsset = true;',
      });
    }
    return route.fallback();
  });
  await page.goto('/');
  await page.locator('.nav-item[data-view="relations"]').click();
  await revealAdvancedGraphControls(page);
  await expect(page.locator('#graph-empty')).toContainText('Graph unavailable');
  expect(rendererRequests).toHaveLength(1);
  const first = new URL(rendererRequests[0]);
  const version = first.searchParams.get('v');
  expect(version).toBeTruthy();
  expect(first.searchParams.has('retry')).toBe(false);

  await page.getByRole('button', { name: 'Reload data' }).click();
  await expect(page.locator('#graph-count')).toContainText('3 entities · 1 relations');
  expect(rendererRequests).toHaveLength(2);
  // The retry keeps the release's cache key and only adds a fresh retry marker.
  const second = new URL(rendererRequests[1]);
  expect(second.searchParams.get('v')).toBe(version);
  expect(second.searchParams.get('retry')).toBe('1');
});

test('Ledger applies each Galaxy preference migration once', async ({ page }) => {
  const key = 'engraphis-ledger-graph-preferences-v1';
  const writePreferences = preferences => page.evaluate(({ storageKey, value }) => {
    localStorage.setItem(storageKey, JSON.stringify(value));
  }, { storageKey: key, value: preferences });
  const readPreferences = () => page.evaluate(storageKey => {
    const value = localStorage.getItem(storageKey);
    return value === null ? null : JSON.parse(value);
  }, key);

  await mockApi(page);
  await page.goto('/');
  await expect(page.locator('#graph-repel')).toHaveValue('100');
  await expect(page.locator('#graph-link')).toHaveValue('8');
  await expect(page.locator('#graph-gravity')).toHaveValue('72');
  // A first-time dashboard may use the new HTML default without manufacturing preferences.
  expect(await readPreferences()).toBeNull();

  await page.evaluate(() => {
    [['graph-repel', '120'], ['graph-link', '80'], ['graph-gravity', '400']]
      .forEach(([id, value]) => {
        const control = document.getElementById(id);
        control.value = value;
        control.dispatchEvent(new Event('input', { bubbles: true }));
      });
    document.getElementById('graph-reset-tuning').click();
  });
  await expect(page.locator('#graph-repel')).toHaveValue('100');
  await expect(page.locator('#graph-link')).toHaveValue('8');
  await expect(page.locator('#graph-gravity')).toHaveValue('72');

  await writePreferences({
    preset: 'galaxy', style: 'solar', tuning: { repel: 48, link: 8, gravity: 0 },
    layers: { temporal: false, entity: true, causal: false, semantic: true, code: false },
  });
  await page.reload();
  await expect(page.locator('#graph-repel')).toHaveValue('100');
  await expect(page.locator('#graph-gravity')).toHaveValue('0');
  const migrated = await readPreferences();
  expect(migrated.physicsVersion).toBe(6);
  expect(migrated.preset).toBe('galaxy');
  expect(migrated.style).toBe('solar');
  expect(migrated.tuning.repel).toBe(100);
  expect(migrated.tuning.link).toBe(8);
  expect(migrated.tuning.gravity).toBe(0);
  expect(migrated.layers).toEqual({
    temporal: false, entity: true, causal: false, semantic: true, code: false,
  });

  await writePreferences({
    preset: 'galaxy', style: 'solar', tuning: { repel: 100, link: 8, gravity: 96 },
  });
  await page.reload();
  // v5 raised the retired 96 default to 120; v6 recalibrates that same default to 72.
  await expect(page.locator('#graph-gravity')).toHaveValue('72');
  const migratedGravity = await readPreferences();
  expect(migratedGravity.physicsVersion).toBe(6);
  expect(migratedGravity.tuning.gravity).toBe(72);

  await writePreferences({
    preset: 'galaxy', style: 'galaxy', tuning: { repel: 73, link: 21, gravity: 0 },
  });
  await page.reload();
  await expect(page.locator('#graph-repel')).toHaveValue('73');
  await expect(page.locator('#graph-link')).toHaveValue('21');
  await expect(page.locator('#graph-gravity')).toHaveValue('0');
  const custom = await readPreferences();
  expect(custom.physicsVersion).toBe(6);
  expect(custom.tuning.repel).toBe(73);
  expect(custom.tuning.link).toBe(21);
  expect(custom.tuning.gravity).toBe(0);

  // A later migration must not reinterpret a previously versioned user choice.
  for (const physicsVersion of [4, 5]) {
    for (const repel of [48, 60]) {
      await writePreferences({
        physicsVersion, preset: 'galaxy', tuning: { repel, gravity: 96 },
      });
      await page.reload();
      await expect(page.locator('#graph-repel')).toHaveValue(String(repel));
      // Version 4 used 96 by default; in version 5 it is an explicit custom choice.
      const expectedGravity = physicsVersion < 5 ? 72 : 96;
      await expect(page.locator('#graph-gravity')).toHaveValue(String(expectedGravity));
      const saved = await readPreferences();
      expect(saved.physicsVersion).toBe(6);
      expect(saved.tuning.repel).toBe(repel);
      expect(saved.tuning.gravity).toBe(expectedGravity);
    }
  }

  // A genuinely chosen value that is not a retired default is never rewritten.
  await writePreferences({ physicsVersion: 5, preset: 'galaxy', tuning: { repel: 100, gravity: 150 } });
  await page.reload();
  await expect(page.locator('#graph-gravity')).toHaveValue('150');
  expect((await readPreferences()).tuning.gravity).toBe(150);

  // The v3 reset applies only to snapshots older than v3, even after a v6 upgrade.
  for (const physicsVersion of [3, 4]) {
    const spacetimeTuning = { gravitationalConstant: 200, blackHoleMass: 500,
      localGravitationalConstant: 200, damping: 0, springStiffness: 100 };
    await writePreferences({ physicsVersion, preset: 'galaxy',
      tuning: { repel: 400, link: 80, gravity: 400 }, spacetimeTuning });
    await page.reload();
    await expect(page.locator('#graph-repel')).toHaveValue('400');
    await expect(page.locator('#graph-gravity')).toHaveValue('400');
    const saved = await readPreferences();
    expect(saved.tuning).toMatchObject({ repel: 400, link: 80, gravity: 400 });
    expect(saved.spacetimeTuning).toMatchObject(spacetimeTuning);
  }
});

test('Ledger migrates only the complete retired spacetime vector', async ({ page }) => {
  const key = 'engraphis-ledger-graph-preferences-v1';
  await mockApi(page);
  await page.goto('/');
  const readPreferences = () => page.evaluate(storageKey =>
    JSON.parse(localStorage.getItem(storageKey)), key);
  const cases = [
    [{ gravitationalConstant: 100, blackHoleMass: 160, localGravitationalConstant: 100 },
      { gravitationalConstant: 60, blackHoleMass: 96, localGravitationalConstant: 60 }],
    [{ gravitationalConstant: 100, blackHoleMass: 240, localGravitationalConstant: 100 }],
    [{ gravitationalConstant: 150, blackHoleMass: 160, localGravitationalConstant: 75 }],
    [{ gravitationalConstant: 100, blackHoleMass: 250 }],
  ];
  for (const [saved, migrated = saved] of cases) {
    const spacetimeTuning = { ...saved, damping: 7, springStiffness: 25 };
    await page.evaluate(({ storageKey, value }) => {
      localStorage.setItem(storageKey, JSON.stringify(value));
    }, { storageKey: key, value: { physicsVersion: 5, preset: 'galaxy', spacetimeTuning } });
    await page.reload();
    const actual = await readPreferences();
    expect(actual.physicsVersion).toBe(6);
    expect(actual.spacetimeTuning).toMatchObject({ ...migrated, damping: 7, springStiffness: 25 });
    await page.reload();
    expect(await readPreferences()).toEqual(actual);
  }
});

test('Ledger deadline includes stalled graph assets and Reload data starts a fresh attempt', async ({ page }) => {
  await page.addInitScript(() => {
    const nativeSetTimeout = window.setTimeout.bind(window);
    let shortenedGraphDeadline = false;
    window.setTimeout = (callback, delay, ...args) => {
      const firstGraphDeadline = delay === 60_000 && !shortenedGraphDeadline;
      if (firstGraphDeadline) shortenedGraphDeadline = true;
      return nativeSetTimeout(callback, firstGraphDeadline ? 80 : delay, ...args);
    };
  });
  await mockApi(page);
  let releaseStalledAsset;
  const stalledAsset = new Promise(resolve => { releaseStalledAsset = resolve; });
  let d3Attempts = 0;
  await page.route('**/v2-assets/vendor/d3.min.js*', async route => {
    d3Attempts += 1;
    if (d3Attempts === 1) {
      await stalledAsset;
      return route.abort('failed');
    }
    return route.fallback();
  });
  await page.goto('/');
  await expect(page.locator('#connection-status')).toContainText('Local engine connected');
  await page.locator('.nav-item[data-view="relations"]').click();
  await revealAdvancedGraphControls(page);
  await expect(page.locator('#graph-empty')).toContainText('High-quality graph loading timed out');

  await page.getByRole('button', { name: 'Reload data' }).click();
  await expect(page.locator('#graph-count')).toContainText('3 entities · 1 relations', { timeout: 15000 });
  expect(d3Attempts).toBe(2);
  releaseStalledAsset();
});


test('Ledger opens locally without entering or exposing an access token', async ({ page }) => {
  let opened = false;
  let sessions = 0;
  await mockApi(page);
  await page.route('**/api/bootstrap*', route => opened ? route.fallback() : route.fulfill({
    status: 401, contentType: 'application/json',
    body: JSON.stringify({ error: 'unauthorized', code: 'local_browser_session_required', local_browser: true }),
  }));
  await page.route('**/api/auth/local-session', route => {
    sessions += 1;
    opened = true;
    expect(route.request().postData()).toBeNull();
    return route.fulfill({ contentType: 'application/json',
      body: JSON.stringify({ authenticated: true, review_csrf_token: 'local-test-confirmation' }) });
  });
  await page.goto('/');
  await expect(page.locator('#connection-status')).toContainText('Local engine connected');
  await expect(page.locator('#browser-auth-dialog')).not.toBeVisible();
  expect(sessions).toBe(1);
  expect(page.url()).not.toContain('token');
});

test('Ledger coalesces concurrent local renewals and retries each rejected request once', async ({ page }) => {
  let renewed = false;
  let sessions = 0;
  await mockApi(page);
  await page.route('**/api/**', route => {
    const path = new URL(route.request().url()).pathname;
    if (renewed || path === '/api/bootstrap' || path.startsWith('/api/auth/')) return route.fallback();
    return route.fulfill({ status: 401, contentType: 'application/json',
      body: JSON.stringify({ error: 'unauthorized', code: 'local_browser_session_required', local_browser: true }) });
  });
  await page.route('**/api/auth/local-session', async route => {
    sessions += 1;
    await new Promise(resolve => setTimeout(resolve, 100));
    renewed = true;
    return route.fulfill({ contentType: 'application/json',
      body: JSON.stringify({ authenticated: true, review_csrf_token: 'renewed-confirmation' }) });
  });
  await page.goto('/');
  await expect(page.locator('#connection-status')).toContainText('Local engine connected');
  await expect(page.locator('#browser-auth-dialog')).not.toBeVisible();
  expect(sessions).toBe(1);
});

test('Ledger local renewal failure gives recovery guidance without requesting a token', async ({ page }) => {
  let sessions = 0;
  await mockApi(page);
  await page.route('**/api/bootstrap*', route => route.fulfill({
    status: 401, contentType: 'application/json',
    body: JSON.stringify({ error: 'unauthorized', code: 'local_browser_session_required', local_browser: true }),
  }));
  await page.route('**/api/auth/local-session', route => {
    sessions += 1;
    return route.fulfill({ status: 503, contentType: 'application/json',
      body: JSON.stringify({ error: 'temporarily unavailable' }) });
  });
  await page.goto('/');
  await expect(page.locator('#connection-status')).toContainText('Local engine unavailable');
  await expect(page.locator('#connection-banner-detail')).toContainText('Reload this page to retry');
  await expect(page.locator('#browser-auth-dialog')).not.toBeVisible();
  expect(sessions).toBe(1);
});

test('Ledger preserves paid cloud authentication errors without retrying or asking for a local token', async ({ page }) => {
  let bootstraps = 0;
  let sessions = 0;
  await mockApi(page);
  await page.route('**/api/bootstrap*', route => {
    bootstraps += 1;
    return route.fulfill({ status: 401, contentType: 'application/json',
      body: JSON.stringify({ error: 'Reconnect your Engraphis Cloud account.', code: 'cloud_session_expired' }) });
  });
  await page.route('**/api/auth/local-session', route => {
    sessions += 1;
    return route.abort();
  });
  await page.goto('/');
  await expect(page.locator('#connection-banner-detail')).toContainText('Reconnect your Engraphis Cloud account.');
  await expect(page.locator('#browser-auth-dialog')).not.toBeVisible();
  expect(bootstraps).toBe(1);
  expect(sessions).toBe(0);
});


test('Ledger remote entry uses a one-time link and never asks for a token', async ({ page }) => {
  let linked = false;
  let redeemed = 0;
  await mockApi(page);
  await page.route('**/api/bootstrap*', route => linked ? route.fallback() : route.fulfill({
    status: 401,
    contentType: 'application/json',
    body: JSON.stringify({ error: 'unauthorized', code: 'local_browser_session_required', local_browser: false }),
  }));
  await page.route('**/api/auth/handoff', async route => {
    redeemed += 1;
    const code = JSON.parse(route.request().postData() || '{}').code;
    if (code !== 'one-time-code') {
      return route.fulfill({ status: 401, contentType: 'application/json',
        body: JSON.stringify({ error: 'unauthorized' }) });
    }
    linked = true;
    return route.fulfill({ status: 200, contentType: 'application/json',
      body: JSON.stringify({ authenticated: true, review_csrf_token: 'link-confirmation' }) });
  });

  await page.goto('/');
  await expect(page.locator('#browser-auth-dialog')).toHaveCount(0);
  await expect(page.locator('#browser-auth-token')).toHaveCount(0);
  await expect(page.locator('#connection-banner-detail')).toContainText('one-time sign-in link');
  expect(redeemed).toBe(0);

  // A click on the link is a fresh top-level navigation, not an in-page hash change.
  await page.goto('about:blank');
  await page.goto('/#token=one-time-code');
  await expect(page.getByRole('heading', { name: `Home for ${workspace}` })).toBeVisible();
  expect(redeemed).toBe(1);
  expect(page.url()).not.toContain('token');
});

test('Ledger exposes Cloud Sync status and reports partial runs as incomplete', async ({ page }) => {
  const requests = await mockApi(page, {
    syncStatus: {
      available: true,
      ready: true,
      has_key: true,
      key_state: 'ready',
      encryption_available: true,
      local_prerequisites_ready: true,
      last: {
        complete: true, attempted: 2, succeeded: 2, exported: 1,
        added: 1, updated: 0, errors: [],
      },
    },
    syncRun: {
      complete: false, attempted: 2, succeeded: 1, exported: 1,
      added: 0, updated: 0, errors: ['relay unavailable'],
    },
  });
  await page.goto('/');
  await page.getByRole('button', { name: 'Settings' }).click();
  await page.getByRole('tab', { name: 'Cloud Sync' }).click();

  const result = page.locator('#sync-result');
  await expect(result).toContainText('Last sync complete');
  await page.getByRole('button', { name: 'Sync now' }).click();
  await expect(result).toContainText('Last sync incomplete');
  await expect(result).toContainText('1 error');
  expect(requests.syncRuns).toEqual([{}]);
});

test('Ledger treats a Cloud Sync ok:false response as incomplete', async ({ page }) => {
  await mockApi(page, {
    syncStatus: {
      available: true, ready: true, has_key: true, key_state: 'ready',
      encryption_available: true, local_prerequisites_ready: true, last: null,
    },
    syncRunOk: false,
    syncRun: {
      complete: true, attempted: 1, succeeded: 1, exported: 1,
      added: 0, updated: 0, errors: [],
    },
  });
  await page.goto('/');
  await page.getByRole('button', { name: 'Settings' }).click();
  await page.getByRole('tab', { name: 'Cloud Sync' }).click();
  await page.getByRole('button', { name: 'Sync now' }).click();

  await expect(page.locator('#sync-result')).toContainText('Last sync incomplete');
  await expect(page.locator('#notice-text')).toContainText('Cloud Sync is incomplete');
});

test('Ledger guides a connected account with a missing Cloud Sync key', async ({ page }) => {
  const requests = await mockApi(page, {
    syncStatus: {
      available: true, ready: false, has_key: false, key_state: 'missing',
      encryption_available: false, local_prerequisites_ready: false, last: null,
    },
  });
  await page.goto('/');
  await page.getByRole('button', { name: 'Settings' }).click();
  await page.getByRole('tab', { name: 'Cloud Sync' }).click();

  const result = page.locator('#sync-result');
  await expect(result).toContainText('ConnectionConnected');
  await expect(result).toContainText('Encryption keyNot configured');
  await expect(result).toContainText('ENGRAPHIS_SYNC_E2EE_KEY');
  await expect(result.getByRole('button', { name: 'Sync now' })).toBeDisabled();
  await expect(result.getByRole('link', { name: 'Cloud Sync setup guide' })).toHaveAttribute(
    'href', /docs\/SYNC\.md#configure-a-customer-installation$/,
  );
  expect(requests.syncRuns).toEqual([]);
});

test('Ledger creates a Cloud Sync key once and confirms it was stored', async ({ page }) => {
  const requests = await mockApi(page, {
    syncStatus: {
      available: true, ready: false, has_key: false, key_state: 'missing',
      can_generate_key: true, can_rotate_key: false,
      encryption_available: true, local_prerequisites_ready: false, last: null,
    },
    syncStatusAfterKey: {
      available: true, ready: true, has_key: true, key_state: 'ready',
      can_generate_key: false, can_rotate_key: true,
      encryption_available: true, local_prerequisites_ready: true, last: null,
    },
    syncKey: 'A'.repeat(43),
  });
  await page.goto('/?view=manage&tab=sync');

  const result = page.locator('#sync-result');
  await result.getByRole('button', { name: 'Create sync key' }).click();
  await expect(result).toContainText('Cloud Sync key created');
  await expect(result.locator('.sync-key-value')).toHaveText('A'.repeat(43));
  expect(requests.syncKeyRequests).toEqual([{ rotate: false }]);

  await result.getByRole('button', { name: 'I stored the key' }).click();
  await expect(result).toContainText('Encryption keyValid');
  await expect(result).toContainText('Sync readinessReady');
  expect(requests.syncRuns).toEqual([]);
});

test('Ledger explains an invalid Cloud Sync key without exposing it', async ({ page }) => {
  const requests = await mockApi(page, {
    syncStatus: {
      available: true, ready: false, has_key: false, key_state: 'invalid',
      encryption_available: false, local_prerequisites_ready: false, last: null,
    },
  });
  await page.goto('/');
  await page.getByRole('button', { name: 'Settings' }).click();
  await page.getByRole('tab', { name: 'Cloud Sync' }).click();

  const result = page.locator('#sync-result');
  await expect(result).toContainText('Encryption keyInvalid');
  await expect(result).toContainText(
    'The saved Cloud Sync encryption key is invalid. Generate a replacement'
  );
  await expect(result.getByRole('button', { name: 'Sync now' })).toBeDisabled();
  expect(requests.syncRuns).toEqual([]);
});

test('Ledger keeps a ready read-only Cloud Sync pull actionable', async ({ page }) => {
  const requests = await mockApi(page, {
    syncStatus: {
      available: true, ready: true, has_key: true, key_state: 'ready',
      encryption_available: true, local_prerequisites_ready: true,
      read_only: true, last: null,
    },
  });
  await page.goto('/');
  await page.getByRole('button', { name: 'Settings' }).click();
  await page.getByRole('tab', { name: 'Cloud Sync' }).click();

  const result = page.locator('#sync-result');
  await expect(result).toContainText('ModeRead only · pull without upload');
  await expect(result).toContainText('Sync readinessReady');
  await result.getByRole('button', { name: 'Sync now' }).click();
  await expect(result).toContainText('Last sync complete');
  expect(requests.syncRuns).toEqual([{}]);
});

test('Ledger does not present a 0/0 Cloud Sync round as first value', async ({ page }) => {
  await mockApi(page, {
    syncStatus: {
      available: true, ready: true, has_key: true, key_state: 'ready',
      encryption_available: true, local_prerequisites_ready: true, last: null,
    },
    syncRun: {
      complete: true, attempted: 0, succeeded: 0, exported: 0,
      added: 0, updated: 0, errors: [],
    },
  });
  await page.goto('/?view=manage&tab=sync');
  await page.getByRole('button', { name: 'Sync now' }).click();
  await expect(page.locator('#sync-result')).toContainText('no eligible shared workspaces');
  await expect(page.locator('#notice-text')).toContainText('No eligible shared workspaces were synced');
  await page.getByRole('button', { name: 'Review workspaces' }).click();
  await expect(page.getByRole('tab', { name: 'Workspaces' })).toHaveAttribute('aria-selected', 'true');
  await expect(page.getByRole('button', { name: 'Share for Cloud Sync' })).toHaveCount(0);
});

test('A personal Team workspace needs explicit consent before sharing for Cloud Sync', async ({ page }) => {
  const requests = await mockApi(page, { workspaces: [
    { name: workspace, memories: 2, visibility: 'personal', can_change_access: true },
    { name: 'shared-team', memories: 1, visibility: 'shared', can_change_access: false },
  ] });
  await page.goto('/?view=manage');
  await page.getByRole('tab', { name: 'Workspaces' }).click();
  const share = page.getByRole('button', { name: 'Share for Cloud Sync' });
  await expect(share).toHaveCount(1);

  await share.click();
  await answerActionDialog(page, {
    accept: false, expectText: ['signed-in Team members', 'encrypted Cloud Sync'],
  });
  expect(requests.visibilityChanges).toEqual([]);

  await share.click();
  await answerActionDialog(page);
  await expect(page.locator('#notice-text')).toContainText('shared and eligible for Cloud Sync');
  expect(requests.visibilityChanges).toEqual([
    { workspace, visibility: 'shared', confirmed: true },
  ]);
  await expect(share).toHaveCount(0);

  const unshare = page.getByRole('button', { name: 'Make personal' });
  await expect(unshare).toHaveCount(1);
  await unshare.click();
  await answerActionDialog(page, { expectText: ['does not erase data already uploaded'] });
  await expect(page.locator('#notice-text')).toContainText('excluded from future Cloud Sync');
  expect(requests.visibilityChanges).toEqual([
    { workspace, visibility: 'shared', confirmed: true },
    { workspace, visibility: 'personal', confirmed: true },
  ]);
});

test('Ledger initializes hosted automation only after an explicit upload action', async ({ page }) => {
  const requests = await mockApi(page, {
    automationPolicy: {
      enabled: false,
      cadence_hours: 24,
      dream_enabled: true,
      dream_min_new: 25,
      dream_idle_minutes: 15,
      infer: false,
      version: 0,
      bootstrap_required: true,
    },
    automationBootstrap: {
      enabled: true,
      cadence_hours: 24,
      dream_enabled: true,
      dream_min_new: 25,
      dream_idle_minutes: 15,
      infer: false,
      version: 1,
    },
  });
  await page.goto('/');
  await page.getByRole('button', { name: 'Settings' }).click();
  await page.getByRole('tab', { name: 'Automation' }).click();

  const result = page.locator('#automation-result');
  await expect(result).toContainText('No upload occurs until you choose this action.');
  await expect(page.locator('#automation-enabled')).toHaveCount(0);
  await page.getByRole('button', { name: 'Initialize hosted automation' }).click();
  await answerActionDialog(page, { expectText: ['upload one bounded snapshot'] });
  await expect(page.locator('#automation-enabled')).toBeChecked();
  expect(requests.automationBootstraps).toEqual([workspace]);
  expect(requests.automationPolicies).toEqual([]);
});

test('provenance merges audit seconds and receipt milliseconds chronologically', async ({ page }) => {
  await mockApi(page, {
    audit: [{ id: 'aud_older', ts: 1_700_000_100, action: 'older audit action' }],
    receipts: [{ id: 'rcpt_newer', ts_ms: 1_700_000_200_000, operation: 'newer receipt operation' }],
  });
  await page.goto('/');

  await page.getByRole('button', { name: 'Activity history, sources and receipts' }).click();
  await page.getByRole('tab', { name: 'Audit & receipts' }).click();

  const cards = page.locator('#audit-list .audit-card');
  await expect(cards).toHaveCount(2);
  await expect(cards.nth(0)).toContainText('newer receipt operation');
  await expect(cards.nth(1)).toContainText('older audit action');
});

test('memory listings open the editable Library detail from every dashboard view', async ({ page }) => {
  await mockApi(page);
  await page.goto('/');

  await page.getByRole('button', { name: 'Library memories and imports' }).click();
  const libraryOptions = page.locator('#library-list [role="option"]');
  await expect(libraryOptions.first()).toHaveAttribute('tabindex', '0');
  await expect(libraryOptions.nth(1)).toHaveAttribute('tabindex', '-1');
  await libraryOptions.first().press('ArrowDown');
  await expect(libraryOptions.nth(1)).toHaveAttribute('tabindex', '0');
  await page.getByRole('button', { name: 'Home setup, reviews and activity' }).click();

  await page.locator('#proactive-list [data-memory-id="mem_database"]').click();
  await expect(page.locator('#memory-detail h2')).toHaveText('Database choice');
  await expect(page.locator('#memory-detail').getByRole('button', { name: 'Edit' })).toBeVisible();
  await expect(page.locator('#memory-detail').getByRole('button', { name: 'Retire' })).toBeVisible();

  await page.getByRole('button', { name: 'Ask grounded answers' }).click();
  await page.getByRole('textbox', { name: 'Question' }).fill('Which database?');
  await page.getByRole('button', { name: 'Grounded answer', exact: true }).click();
  await page.locator('#answer-panel [data-memory-id="mem_database"]').click();
  await expect(page.locator('#memory-detail h2')).toHaveText('Database choice');

  await page.getByRole('button', { name: 'Activity history, sources and receipts' }).click();
  await page.getByLabel('Claim or topic').fill('Which database?');
  await page.getByRole('button', { name: 'Trace belief' }).click();
  await page.locator('#why-result [data-memory-id="mem_safety"]').click();
  await expect(page.locator('#memory-detail h2')).toHaveText('Safe rendering');

  await page.getByRole('button', { name: 'Activity history, sources and receipts' }).click();
  await page.getByRole('tab', { name: 'Timeline' }).click();
  await page.locator('#timeline-input').fill('database');
  await page.getByRole('button', { name: 'Show history' }).click();
  await page.locator('#timeline-result [data-memory-id="mem_database"]').click();
  await expect(page.locator('#memory-detail h2')).toHaveText('Database choice');
});

test('switching workspaces clears a stale memory editor before it can write elsewhere', async ({ page }) => {
  const otherWorkspace = 'ledger-other';
  await mockApi(page, {
    workspaces: [
      { name: workspace, memories: memories.length },
      { name: otherWorkspace, memories: 1 },
    ],
    memoriesByWorkspace: {
      [workspace]: memories,
      [otherWorkspace]: [{
        id: 'mem_other', title: 'Other workspace memory', content: 'Separate evidence.',
        memory_type: 'semantic', ingested_at: Date.now() / 1000,
      }],
    },
  });
  await page.goto('/');
  await page.getByRole('button', { name: 'Library memories and imports' }).click();
  await page.locator('#library-list [data-memory-id="mem_database"]').click();
  await expect(page.locator('#memory-detail h2')).toHaveText('Database choice');
  await page.locator('#memory-detail').getByRole('button', { name: 'Edit' }).click();
  await expect(page.locator('#memory-editor')).toBeVisible();

  await page.getByLabel('Active workspace').selectOption(otherWorkspace);

  await expect(page.locator('#memory-editor')).toBeHidden();
  await expect(page.locator('#memory-detail')).toBeHidden();
  await expect(page.locator('#library-list')).toContainText('Other workspace memory');
  await expect(page.locator('#library-list')).not.toContainText('Database choice');
});

test('late Ask, audit, and automation responses cannot cross workspace boundaries', async ({ page }) => {
  const otherWorkspace = 'ledger-other';
  let releaseAsk;
  let resolveAskStarted;
  let askCompleted = 0;
  const askGate = new Promise(resolve => { releaseAsk = resolve; });
  const askStarted = new Promise(resolve => { resolveAskStarted = resolve; });
  let delayAudit = false;
  let releaseAudit;
  let resolveAuditStarted;
  let auditCompleted = 0;
  const auditGate = new Promise(resolve => { releaseAudit = resolve; });
  const auditStarted = new Promise(resolve => { resolveAuditStarted = resolve; });
  let delayAutomation = false;
  let releaseAutomation;
  let resolveAutomationStarted;
  let automationCompleted = 0;
  let savedAutomation = null;
  const automationGate = new Promise(resolve => { releaseAutomation = resolve; });
  const automationStarted = new Promise(resolve => { resolveAutomationStarted = resolve; });

  await mockApi(page, {
    workspaces: [
      { name: workspace, memories: memories.length },
      { name: otherWorkspace, memories: 1 },
    ],
    memoriesByWorkspace: {
      [workspace]: memories,
      [otherWorkspace]: [{
        id: 'mem_other', title: 'Other workspace memory', content: 'Separate evidence.',
        memory_type: 'semantic', ingested_at: Date.now() / 1000,
      }],
    },
  });
  await page.route('**/api/answer*', async route => {
    const request = route.request();
    const requestUrl = new URL(request.url());
    const selected = requestUrl.searchParams.get('workspace')
      || JSON.parse(request.postData() || '{}').workspace;
    if (selected === workspace) {
      resolveAskStarted();
      await askGate;
      askCompleted += 1;
    }
    return route.fulfill({
      status: 200,
      contentType: 'application/json',
      body: JSON.stringify({
        query: 'workspace boundary',
        grounded: true,
        abstained: false,
        answer: `${selected} grounded answer [1]`,
        support: 0.9,
        citations: [{
          n: 1, id: `mem_${selected}`, title: `${selected} citation`,
          content: `${selected} evidence`, support: 0.9,
        }],
        retrieval_preview: [{
          id: `raw_${selected}`, title: `${selected} raw result`,
          content: `${selected} raw evidence`, memory_type: 'semantic',
        }],
      }),
    });
  });
  for (const endpoint of ['audit', 'receipts', 'context-savings']) {
    await page.route(`**/api/${endpoint}*`, async route => {
      const requestUrl = new URL(route.request().url());
      const selected = requestUrl.searchParams.get('workspace');
      if (delayAudit && selected === workspace) {
        resolveAuditStarted();
        await auditGate;
        auditCompleted += 1;
      }
      const body = endpoint === 'audit'
        ? { audit: [{
          id: `aud_${selected}`, actor: 'tester', action: `${selected} audit`,
          timestamp: Date.now() / 1000,
        }] }
        : endpoint === 'receipts'
          ? { receipts: [{
            id: `receipt_${selected}`, operation: `${selected} receipt`,
            created_at: Date.now() / 1000, verified: true,
          }] }
          : {
            format: 'engraphis-context-savings/1',
            scope: { workspace: 'all' },
            workspace_count: 2,
            period: { from_ts: null, to_ts: null },
            release_version: null,
            estimated: {
              eligible_receipt_count: 2,
              baseline_tokens: 4096,
              emitted_tokens: 2048,
              saved_tokens: 2048,
              savings_ratio: 0.5,
              confidence: 'high',
              by_basis: [{
                basis: 'adaptive_history',
                confidence: 'high',
                baseline_tokens: 4096,
                emitted_tokens: 2048,
                saved_tokens: 2048,
                receipt_count: 2,
              }],
              by_token_counter: [{ token_counter: 'test-counter', receipt_count: 2, saved_tokens: 2048 }],
            },
          };
      return route.fulfill({
        status: 200,
        contentType: 'application/json',
        body: JSON.stringify(body),
      });
    });
  }
  await page.route('**/api/automation*', async route => {
    const request = route.request();
    const requestUrl = new URL(request.url());
    const selected = requestUrl.searchParams.get('workspace');
    if (request.method() === 'POST') {
      savedAutomation = {
        workspace: selected,
        body: JSON.parse(request.postData() || '{}'),
      };
    } else if (delayAutomation && selected === workspace) {
      resolveAutomationStarted();
      await automationGate;
      automationCompleted += 1;
    }
    return route.fulfill({
      status: 200,
      contentType: 'application/json',
      body: JSON.stringify({
        enabled: false,
        cadence_hours: selected === workspace ? 24 : 72,
        dream_enabled: false,
        dream_min_new: 25,
        dream_idle_minutes: 30,
        infer: false,
      }),
    });
  });

  await page.goto('/');
  await page.getByRole('button', { name: 'Ask grounded answers' }).click();
  await page.getByRole('textbox', { name: 'Question' }).fill('Workspace boundary?');
  await page.getByRole('button', { name: 'Grounded answer', exact: true }).click();
  await askStarted;
  await page.getByLabel('Active workspace').selectOption(otherWorkspace);
  await expect(page.locator('#today-title')).toHaveText(`Home for ${otherWorkspace}`);
  await page.getByRole('textbox', { name: 'Question' }).fill('Workspace boundary?');
  await page.getByRole('button', { name: 'Grounded answer', exact: true }).click();
  await expect(page.locator('#answer-panel')).toContainText(`${otherWorkspace} grounded answer`);
  releaseAsk();
  await expect.poll(() => askCompleted).toBe(1);
  await expect(page.locator('#answer-panel')).toContainText(`${otherWorkspace} grounded answer`);
  await expect(page.locator('#answer-panel')).not.toContainText(`${workspace} grounded answer`);

  await page.getByLabel('Active workspace').selectOption(workspace);
  await expect(page.locator('#today-title')).toHaveText(`Home for ${workspace}`);
  delayAudit = true;
  await page.getByRole('button', { name: 'Activity history, sources and receipts' }).click();
  await page.getByRole('tab', { name: 'Audit & receipts' }).click();
  await auditStarted;
  await page.getByLabel('Active workspace').selectOption(otherWorkspace);
  await page.getByRole('tab', { name: 'Audit & receipts' }).click();
  await expect(page.locator('#audit-list')).toContainText(`${otherWorkspace} audit`);
  releaseAudit();
  // Audit and receipts remain workspace-scoped. Context savings is now a global visible-
  // workspace aggregate, so it deliberately carries no workspace query to join this gate.
  await expect.poll(() => auditCompleted).toBe(2);
  await expect(page.locator('#audit-list')).toContainText(`${otherWorkspace} audit`);
  await expect(page.locator('#audit-list')).not.toContainText(`${workspace} audit`);

  await page.getByLabel('Active workspace').selectOption(workspace);
  delayAutomation = true;
  await page.getByRole('button', { name: 'Settings' }).click();
  await page.getByRole('tab', { name: 'Automation' }).click();
  await automationStarted;
  await page.getByLabel('Active workspace').selectOption(otherWorkspace);
  await page.getByRole('tab', { name: 'Automation' }).click();
  const form = page.locator('#automation-result form');
  await expect(form).toHaveAttribute('data-workspace', otherWorkspace);
  await expect(page.locator('#automation-cadence')).toHaveValue('72');
  releaseAutomation();
  await expect.poll(() => automationCompleted).toBe(1);
  await expect(form).toHaveAttribute('data-workspace', otherWorkspace);
  await expect(page.locator('#automation-cadence')).toHaveValue('72');

  await page.locator('#automation-cadence').fill('96');
  await form.getByRole('button', { name: 'Save hosted policy' }).click();
  await expect.poll(() => savedAutomation && savedAutomation.workspace).toBe(otherWorkspace);
  expect(savedAutomation.body.cadence_hours).toBe(96);
});

test('late provenance and plan responses cannot cross workspace boundaries', async ({ page }) => {
  const workspace = 'ledger-e2e';
  const otherWorkspace = 'ledger-other';
  await mockApi(page, {
    workspaces: [
      { name: workspace, description: 'Primary' },
      { name: otherWorkspace, description: 'Other' },
    ],
  });

  const whyGate = {};
  whyGate.promise = new Promise(resolve => { whyGate.release = resolve; });
  const whyStarted = new Promise(resolve => { whyGate.started = resolve; });
  const timelineGate = {};
  timelineGate.promise = new Promise(resolve => { timelineGate.release = resolve; });
  const timelineStarted = new Promise(resolve => { timelineGate.started = resolve; });
  const plansGate = {};
  plansGate.promise = new Promise(resolve => { plansGate.release = resolve; });
  const plansStarted = new Promise(resolve => { plansGate.started = resolve; });
  let delayWhy = false;
  let delayTimeline = false;
  let delayPlans = false;

  let whyCompleted = 0;
  let timelineCompleted = 0;
  let plansCompleted = 0;
  const scopedMemory = (selected, suffix) => ({
    id: `mem_${suffix}_${selected}`,
    title: `${selected} ${suffix}`,
    content: `${selected} ${suffix} evidence`,
    memory_type: 'semantic',
    ingested_at: Date.now() / 1000,
  });
  await page.route('**/api/why*', async route => {
    const selected = new URL(route.request().url()).searchParams.get('workspace');
    if (delayWhy && selected === workspace) {
      whyGate.started();
      await whyGate.promise;
      whyCompleted += 1;
    }
    return route.fulfill({
      status: 200,
      contentType: 'application/json',
      body: JSON.stringify({ answer: [scopedMemory(selected, 'belief')], supersedes: [] }),
    });
  });
  await page.route('**/api/timeline*', async route => {
    const selected = new URL(route.request().url()).searchParams.get('workspace');
    if (delayTimeline && selected === workspace) {
      timelineGate.started();
      await timelineGate.promise;
      timelineCompleted += 1;
    }
    return route.fulfill({
      status: 200,
      contentType: 'application/json',
      body: JSON.stringify({ history: [scopedMemory(selected, 'timeline')] }),
    });
  });
  await page.route('**/api/license*', async route => {
    const selected = new URL(route.request().url()).searchParams.get('workspace');
    if (delayPlans && selected === workspace) {
      plansGate.started();
      await plansGate.promise;
      plansCompleted += 1;
    }
    return route.fulfill({
      status: 200,
      contentType: 'application/json',
      body: JSON.stringify({
        plan: selected === otherWorkspace ? 'team' : selected === workspace ? 'pro' : 'free',
        plan_source: 'session',
        cloud_access_active: true,
        trial: { available: false },
      }),
    });
  });

  try {
    await page.goto('/');
    await page.getByRole('button', { name: 'Activity history, sources and receipts' }).click();
    delayWhy = true;
    await page.getByLabel('Claim or topic').fill('Workspace boundary');
    await page.getByRole('button', { name: 'Trace belief' }).click();
    await whyStarted;
    await page.getByLabel('Active workspace').selectOption(otherWorkspace);
    await page.getByLabel('Claim or topic').fill('Workspace boundary');
    await page.getByRole('button', { name: 'Trace belief' }).click();
    await expect(page.locator('#why-result')).toContainText(`${otherWorkspace} belief`);
    whyGate.release();
    await expect.poll(() => whyCompleted).toBe(1);
    await expect(page.locator('#why-result')).not.toContainText(`${workspace} belief`);

    await page.getByLabel('Active workspace').selectOption(workspace);
    await page.getByRole('tab', { name: 'Timeline' }).click();
    delayTimeline = true;
    await page.locator('#timeline-input').fill('Workspace boundary');
    await page.getByRole('button', { name: 'Show history' }).click();
    await timelineStarted;
    await page.getByLabel('Active workspace').selectOption(otherWorkspace);
    await page.locator('#timeline-input').fill('Workspace boundary');
    await page.getByRole('button', { name: 'Show history' }).click();
    await expect(page.locator('#timeline-result')).toContainText(`${otherWorkspace} timeline`);
    timelineGate.release();
    await expect.poll(() => timelineCompleted).toBe(1);
    await expect(page.locator('#timeline-result')).not.toContainText(`${workspace} timeline`);

    await page.getByLabel('Active workspace').selectOption(workspace);
    await page.getByRole('button', { name: 'Settings' }).click();
    delayPlans = true;
    await page.getByRole('tab', { name: 'Plans & billing' }).click();
    await plansStarted;
    await page.getByLabel('Active workspace').selectOption(otherWorkspace);
    const teamCard = page.locator('#plan-cards .plan-card')
      .filter({ has: page.locator('h2', { hasText: 'Team' }) });
    await expect(teamCard.locator('.eyebrow')).toHaveText('Current plan');
    plansGate.release();
    await expect.poll(() => plansCompleted).toBe(1);
    await expect(teamCard.locator('.eyebrow')).toHaveText('Current plan');
  } finally {
    whyGate.release();
    timelineGate.release();
    plansGate.release();
  }
});

test('Ask keeps the raw retrieval preview alongside its single grounded answer', async ({ page }) => {
  const rawOnlyCandidate = {
    id: 'mem_raw_only',
    title: 'Uncited raw candidate',
    content: 'This candidate is shown for inspection but is not a grounded citation.',
    memory_type: 'semantic',
    ingested_at: Date.now() / 1000,
  };
  const requests = await mockApi(page, { rawCandidates: [memories[0], rawOnlyCandidate] });
  await page.goto('/');

  await page.getByRole('button', { name: 'Ask grounded answers' }).click();
  await page.getByRole('textbox', { name: 'Question' }).fill('Which database?');
  await page.getByRole('button', { name: 'Grounded answer', exact: true }).click();

  await expect(page.locator('#answer-panel').getByText('Postgres 16 is the main database. [1]'))
    .toBeVisible();
  await page.locator('.retrieval-details summary').click();
  await expect(page.locator('#retrieval-list').getByRole('heading', {
    name: 'Uncited raw candidate',
  })).toBeVisible();
  expect(requests.filter(path => path === '/answer')).toHaveLength(1);
  expect(requests.filter(path => path === '/recall')).toHaveLength(0);
});

test('Explore uses the visual explorer controls and applies their state', async ({ page }) => {
  await mockApi(page);
  await page.goto('/');
  const initialGraphRequest = page.waitForRequest(request => {
    const url = new URL(request.url());
    return url.pathname === '/api/graph/scene'
      && url.searchParams.get('level') === 'overview'
      && url.searchParams.get('node_limit') === '1500'
      && url.searchParams.get('edge_limit') === '3000'
      && !url.searchParams.has('connected_only');
  });
  await page.locator('.nav-item[data-view="relations"]').click();
  await revealAdvancedGraphControls(page);
  await initialGraphRequest;
  await expect(page.locator('#graph-count')).toContainText('3 entities · 1 relations');

  await expect(page.getByRole('tab', { name: 'Explore' })).toHaveAttribute('aria-selected', 'true');
  await expect(page.getByPlaceholder('Find an entity…')).toBeVisible();
  await expect(page.getByPlaceholder('Filter to a repository or topic…')).toBeVisible();
  await expect(page.getByRole('button', { name: 'Cyber' })).toHaveAttribute('aria-pressed', 'true');
  await expect(page.getByRole('button', { name: 'Galaxy gravity' })).toHaveAttribute('aria-pressed', 'true');
  await expect(page.getByLabel('Size by')).toHaveValue('evidence_mass');
  await expect(page.getByLabel('Size by')).toBeDisabled();
  await expect(page.locator('#graph-repel-label')).toHaveText('Orbital speed');
  await expect(page.locator('#graph-repel')).toHaveValue('100');
  await expect(page.locator('#graph-link-label')).toHaveText('Link distance · tight ↔ loose');
  await expect(page.locator('#graph-link')).toHaveValue('8');
  await expect(page.locator('#graph-gravity-label')).toHaveText('Galactic gravity · loose ↔ tight');
  await expect(page.locator('#graph-gravity')).toHaveValue('72');
  await expect(page.getByRole('button', { name: 'Operations' })).toBeVisible();
  await expect(page.getByRole('button', { name: 'People' })).toBeVisible();
  await expect(page.getByRole('button', { name: 'Code ↔ memory' })).toBeVisible();
  await expect(page.locator('#graph-flow-speed')).toHaveValue('45');
  await expect(page.locator('#graph-layer-temporal-count')).toHaveText('15');

  await expect(page.getByRole('button', { name: 'Every node' })).toBeVisible();
  await expect(page.getByRole('button', { name: 'Unlinked nodes' })).toHaveAttribute('aria-pressed', 'true');
  await expect(page.locator('#graph-count')).toContainText('3 entities · 1 relations');
  const hideUnlinkedRequest = page.waitForRequest(request => {
    const url = new URL(request.url());
    return url.pathname === '/api/graph/scene' && url.searchParams.get('connected_only') === 'true';
  });
  await page.getByRole('button', { name: 'Unlinked nodes' }).click();
  await hideUnlinkedRequest;
  await expect(page.getByRole('button', { name: 'Unlinked nodes' })).toHaveAttribute('aria-pressed', 'false');
  await expect(page.locator('#graph-count')).toContainText('2 entities · 1 relations');
  const showUnlinkedRequest = page.waitForRequest(request => {
    const url = new URL(request.url());
    return url.pathname === '/api/graph/scene' && !url.searchParams.has('connected_only');
  });
  await page.getByRole('button', { name: 'Unlinked nodes' }).click();
  await showUnlinkedRequest;
  await expect(page.getByRole('button', { name: 'Unlinked nodes' })).toHaveAttribute('aria-pressed', 'true');
  await expect(page.locator('#graph-count')).toContainText('3 entities · 1 relations');

  const codeRequest = page.waitForRequest(request => {
    const url = new URL(request.url());
    return url.pathname === '/api/graph/scene' && url.searchParams.get('include_code') === 'true';
  });
  await page.getByRole('button', { name: 'Code ↔ memory' }).click();
  await codeRequest;
  await expect(page.getByRole('button', { name: 'Code ↔ memory' })).toHaveAttribute('aria-pressed', 'true');
  await page.getByRole('button', { name: 'Schema drift' }).click();
  await expect(page.getByRole('button', { name: 'Schema drift' })).toHaveAttribute('aria-pressed', 'true');

  await page.locator('#graph-flow-speed').evaluate(control => {
    control.value = '67';
    control.dispatchEvent(new Event('input', { bubbles: true }));
  });
  await expect(page.locator('#graph-flow-speed')).toHaveValue('67');
  await page.locator('#graph-repel').evaluate(control => {
    control.value = '80';
    control.dispatchEvent(new Event('input', { bubbles: true }));
  });
  await expect(page.locator('#graph-repel-output')).toHaveText('80');
  await page.getByRole('button', { name: 'Reset to preset defaults' }).click();
  await expect(page.locator('#graph-repel-output')).toHaveText('48');
  await expect(page.locator('#graph-line-width-output')).toHaveText('0.72');
  await expect(page.locator('#graph-label-density-output')).toHaveText('24');
  await page.getByRole('button', { name: 'Save current' }).click();
  await expect(page.locator('#graph-saved-view-status')).toHaveText('Current graph view saved locally.');

  await page.getByRole('button', { name: 'Galaxy', exact: true }).click();
  await expect(page.locator('#graph-canvas')).toHaveAttribute('data-graph-style', 'galaxy');
  await page.getByRole('button', { name: 'Compact' }).click();
  await expect(page.locator('#graph-mode')).toContainText('Compact');
  await expect(page.locator('#graph-color')).toHaveValue('community');

  const flow = page.getByRole('switch', { name: 'Relation flow' });
  await flow.click();
  await expect(flow).toHaveAttribute('aria-checked', 'false');
  const freeze = page.getByRole('switch', { name: 'Freeze simulation' });
  await expect(freeze).toHaveAttribute('aria-checked', 'false');
  await freeze.click();
  await expect(freeze).toHaveAttribute('aria-checked', 'true');
  await freeze.click();
  await expect(freeze).toHaveAttribute('aria-checked', 'false');
  await freeze.click();
  await expect(freeze).toHaveAttribute('aria-checked', 'true');

  const repoFilter = page.getByPlaceholder('Filter to a repository or topic…');
  await repoFilter.fill('agent-memory');
  await expect(page.locator('#graph-count')).toContainText('2 of 3 entities · 0 relations');
  const download = page.waitForEvent('download');
  await page.getByRole('button', { name: 'Export PNG or JSON' }).click();
  await page.getByRole('button', { name: 'JSON data' }).click();
  const json = JSON.parse(await fs.readFile(await (await download).path(), 'utf8'));
  expect(json.nodes.map(node => node.id).sort()).toEqual(['engraphis', 'unlinked']);
  expect(json.links).toEqual([]);

  const reload = page.getByRole('button', { name: 'Reload data' });
  const filteredReloadResponse = page.waitForResponse(response => {
    const url = new URL(response.url());
    return url.pathname === '/api/graph/scene';
  });
  await reload.click();
  await filteredReloadResponse;
  await expect(reload).toBeEnabled();
  await expect(repoFilter).toHaveValue('agent-memory');
  await expect(page.locator('#graph-count')).toContainText('2 of 3 entities · 0 relations');
  await repoFilter.fill('');
  // Clearing the filter updates the client-side renderer immediately via
  // setRepoFilter(), but the #graph-count text reflects the last server
  // scene response. In overview mode without code overlay, the debounced
  // scheduleGraphRepositoryReload() does not fire, so the count stays at
  // the previous filtered value. Click Reload data to fetch the unfiltered
  // scene and wait for the response before asserting.
  const unfilteredScene = page.waitForRequest(request => {
    const url = new URL(request.url());
    return url.pathname === '/api/graph/scene'
      && !url.searchParams.get('repo');
  });
  await page.getByRole('button', { name: 'Reload data' }).click();
  await unfilteredScene;
  await expect(page.locator('#graph-count')).toContainText('3 entities · 1 relations');

  await page.getByRole('tab', { name: 'Analyse' }).click();
  await expect(page.getByRole('heading', { name: 'Scope' })).toBeVisible();
  await page.getByLabel('Highlight bridges').check();
  await expect(page.locator('#graph-bridge-count')).toHaveText('1 bridge edge');
  await page.getByRole('tab', { name: 'Time' }).click();
  const asOf = page.getByLabel('As of date');
  await expect(asOf).toBeVisible();
  const temporalRequest = page.waitForRequest(request => {
    const url = new URL(request.url());
    return url.pathname === '/api/graph/scene' && url.searchParams.has('as_of')
      && url.searchParams.get('include_history') === 'true';
  });
  await asOf.fill('2021-01-01');
  await temporalRequest;
  await expect(page.locator('#graph-count')).toContainText('1 relations');
  await page.getByLabel('Show superseded ghosts').uncheck();
  await expect(page.locator('#graph-count')).toContainText('0 relations');

  await page.reload();
  await page.locator('.nav-item[data-view="relations"]').click();
  await revealAdvancedGraphControls(page);
  await expect(page.getByRole('button', { name: 'Galaxy', exact: true })).toHaveAttribute('aria-pressed', 'true');
  await expect(page.getByRole('button', { name: 'Compact' })).toHaveAttribute('aria-pressed', 'true');
  await expect(page.locator('#graph-color')).toHaveValue('community');
  await expect(page.locator('#graph-flow-speed')).toHaveValue('45');
  await expect(page.getByRole('switch', { name: 'Relation flow' })).toHaveAttribute('aria-checked', 'false');
  await expect(page.getByRole('switch', { name: 'Freeze simulation' })).toHaveAttribute('aria-checked', 'false');
});

test('degraded code overlay clears its control and subsequent reload request', async ({ page }) => {
  await mockApi(page, { degradeCodeOverlay: true });
  await page.goto('/');
  await page.locator('.nav-item[data-view="relations"]').click();
  await revealAdvancedGraphControls(page);
  const codeControl = page.getByRole('button', { name: 'Code ↔ memory' });
  const degradedResponse = page.waitForResponse(response => {
    const url = new URL(response.url());
    return url.pathname === '/api/graph/scene'
      && url.searchParams.get('include_code') === 'true';
  });

  await codeControl.click();
  await degradedResponse;

  await expect(codeControl).toHaveAttribute('aria-pressed', 'false');
  await expect(page.locator('#notice-banner')).toHaveText(
    'Code overlay needs a repository filter; showing entity relationships only.',
  );

  const noCodeReload = page.waitForRequest(request => {
    const url = new URL(request.url());
    return url.pathname === '/api/graph/scene' && !url.searchParams.has('include_code');
  });
  await page.getByRole('button', { name: 'Reload data' }).click();
  await noCodeReload;
});

test('graph node connections expose linked memory evidence without leaving the graph', async ({ page }) => {
  await mockApi(page);
  await page.goto('/');
  await page.locator('.nav-item[data-view="relations"]').click();
  await revealAdvancedGraphControls(page);
  await page.getByRole('tab', { name: 'Analyse' }).click();
  await expect(page.locator('#graph-top button')).toHaveCount(3);

  const firstGraphFact = page.locator('#graph-top button').first();
  await firstGraphFact.click();
  await expect(page.locator('#graph-connections-dialog')).toBeVisible();
  await expect(page.locator('#graph-connections-list')).toContainText('Engraphis');

  const evidenceRequest = page.waitForRequest(request =>
    new URL(request.url()).pathname === '/api/graph/entities/engraphis/memories'
  );
  await page.locator('#graph-connections-list').getByRole('button', { name: 'Memories' }).click();
  await evidenceRequest;
  await expect(page.locator('#graph-connection-memory-list')).toContainText('Database choice');
  await expect(page.locator('#graph-connections-dialog')).toBeVisible();
  await expect(page.getByRole('button', { name: 'Open in Library' })).toBeVisible();
});

test('historical connections request ghost-edge evidence for live and ghost endpoints', async ({ page }) => {
  await mockApi(page, {
    graphScene: {
      nodes: [
        {
          id: 'live-node', label: 'Origin Node', member_ids: ['live-member'],
          gravity_mass: 4, visual_radius: 8, community_id: 'graph', x: -20, y: 0,
        },
        {
          id: 'canon:ghost:ghost', label: 'Archived Node', ghost: true,
          member_ids: ['archived-member'], gravity_mass: 0, visual_radius: 0,
          community_id: 'history', x: 20, y: 0,
        },
        {
          id: 'historical-live', label: 'Historical Live Node',
          member_ids: ['historical-live-member'], gravity_mass: 2, visual_radius: 6,
          community_id: 'graph', x: 0, y: 20,
        },
      ],
      edges: [
        {
          id: 'historical-ghost-edge', source: 'live-node', target: 'canon:ghost:ghost',
          relation: 'used', ghost: true, rest_length: 18, spring_strength: 0,
        },
        {
          id: 'historical-live-edge', source: 'live-node', target: 'historical-live',
          relation: 'superseded', ghost: true, rest_length: 18, spring_strength: 0,
        },
      ],
      communities: [{ id: 'graph', mass: 4 }],
      community_bridges: [],
      meta: { algorithm_version: 'galaxy-v6', layout_seed: 7 },
    },
  });
  await page.goto('/');
  await page.locator('.nav-item[data-view="relations"]').click();
  await revealAdvancedGraphControls(page);
  await page.getByRole('tab', { name: 'Analyse' }).click();
  await page.locator('#graph-top button').filter({ hasText: 'Origin Node' }).click();
  await expect(page.locator('#graph-connections-list')).toContainText('Archived Node');
  await expect(page.locator('#graph-connections-list')).toContainText('Historical Live Node');

  const evidenceRequest = page.waitForRequest(request => {
    const url = new URL(request.url());
    return url.pathname.endsWith('/memories')
      && url.searchParams.get('member_id') === 'archived-member'
      && url.searchParams.get('include_history') === 'true';
  });
  await page.locator('.graph-connection-row').filter({ hasText: 'Archived Node' })
    .getByRole('button', { name: 'Memories' }).click();
  await evidenceRequest;
  await expect(page.locator('#graph-connection-memory-list')).toContainText('Database choice');

  const liveEndpointRequest = page.waitForRequest(request => {
    const url = new URL(request.url());
    return url.pathname.includes('/graph/entities/historical-live/memories')
      && url.searchParams.get('include_history') === 'true'
      && !url.searchParams.has('member_id');
  });
  await page.locator('.graph-connection-row').filter({ hasText: 'Historical Live Node' })
    .getByRole('button', { name: 'Memories' }).click();
  await liveEndpointRequest;
});

test('changing the time anchor replaces a pending graph request', async ({ page }) => {
  let releaseInitial;
  const initialRelease = new Promise(resolve => { releaseInitial = resolve; });
  let initialStarted;
  const waitForInitial = new Promise(resolve => { initialStarted = resolve; });
  await mockApi(page, {
    deferGraphRequest: async url => {
      if (!url.searchParams.has('as_of') && !url.searchParams.has('connected_only')) {
        initialStarted();
        await initialRelease;
      }
    },
  });
  await page.goto('/');
  await page.locator('.nav-item[data-view="relations"]').click();
  await revealAdvancedGraphControls(page);
  await waitForInitial;

  await page.getByRole('tab', { name: 'Time' }).click();
  const anchored = page.waitForRequest(request => {
    const url = new URL(request.url());
    return url.pathname === '/api/graph/scene'
      && url.searchParams.has('as_of')
      && !url.searchParams.has('connected_only');
  }, { timeout: 5_000 });
  await page.getByLabel('As of date').fill('2021-01-01');
  await anchored;
  releaseInitial();
  await expect(page.locator('#graph-count')).toContainText('1 relations');
});

test('Reload data replaces an identical pending graph request once', async ({ page }) => {
  let releaseFirst;
  const firstGate = new Promise(resolve => { releaseFirst = resolve; });
  let releaseRetry;
  const retryGate = new Promise(resolve => { releaseRetry = resolve; });
  let firstStarted;
  const waitForFirst = new Promise(resolve => { firstStarted = resolve; });
  let retryStarted;
  const waitForRetry = new Promise(resolve => { retryStarted = resolve; });
  let graphAttempts = 0;
  await mockApi(page, {
    deferGraphRequest: async url => {
      if (url.searchParams.has('connected_only')) return;
      graphAttempts += 1;
      if (graphAttempts === 1) {
        firstStarted();
        await firstGate;
      } else if (graphAttempts === 2) {
        retryStarted();
        await retryGate;
      }
    },
  });
  await page.goto('/');
  await page.locator('.nav-item[data-view="relations"]').click();
  await revealAdvancedGraphControls(page);
  await waitForFirst;

  await page.getByRole('button', { name: 'Reload data' }).click();
  await waitForRetry;
  // Busy controls reject a second user action; even a synthetic click cannot churn the request.
  const reload = page.getByRole('button', { name: 'Reloading graph…' });
  await expect(reload).toBeDisabled();
  await reload.evaluate(button => button.click());
  await expect.poll(() => graphAttempts).toBe(2);

  releaseFirst();
  releaseRetry();
  await expect(page.locator('#graph-count')).toContainText('3 entities · 1 relations');
});

test('a custom graph view restores every saved control and server filter', async ({ page }) => {
  await page.route('**/', async route => {
    const response = await route.fetch();
    const html = await response.text();
    await route.fulfill({
      response,
      body: html.replace(
        'data-graph-saved-view="operations" aria-pressed="false">Operations',
        'data-graph-saved-view="custom" aria-pressed="false">Saved custom',
      ),
    });
  });
  await page.addInitScript(() => {
    localStorage.setItem('engraphis-ledger-graph-custom-view-v1', JSON.stringify({
      preset: 'radial', style: 'galaxy', color: 'type', palette: 'ocean',
      flow: false, labels: true, frozen: true,
      tuning: { repel: 80, link: 26, gravity: 12, size: 4, font: 13, linkw: 0.75, labelDensity: 55, flowSpeed: 67 },
      minDegree: 1, depth: 1, showUnlinked: true,
      layers: { temporal: false, entity: true, causal: false, semantic: true, code: true },
      includeCode: true, bridges: true, collapse: true,
      asOf: '2021-01-01', ghosts: false, size: 'betweenness', repoFilter: 'agent-memory',
    }));
  });
  await mockApi(page);
  await page.goto('/');
  await page.locator('.nav-item[data-view="relations"]').click();
  await revealAdvancedGraphControls(page);

  const restored = page.waitForRequest(request => {
    const url = new URL(request.url());
    return url.pathname === '/api/graph/scene' && url.searchParams.has('as_of')
      && url.searchParams.get('include_code') === 'true';
  });
  await page.getByRole('button', { name: 'Saved custom' }).click();
  await restored;

  await expect(page.getByRole('button', { name: 'Galaxy', exact: true })).toHaveAttribute('aria-pressed', 'true');
  await expect(page.getByRole('button', { name: 'Radial' })).toHaveAttribute('aria-pressed', 'true');
  await expect(page.locator('#graph-color')).toHaveValue('type');
  await expect(page.locator('#graph-palette')).toHaveValue('ocean');
  await expect(page.locator('#graph-flow-speed')).toHaveValue('67');
  await expect(page.locator('#graph-repel')).toHaveValue('80');
  await expect(page.getByRole('switch', { name: 'Relation flow' })).toHaveAttribute('aria-checked', 'false');
  await expect(page.getByRole('switch', { name: 'Entity labels' })).toHaveAttribute('aria-checked', 'true');
  await expect(page.getByRole('switch', { name: 'Freeze simulation' })).toHaveAttribute('aria-checked', 'false');
  await expect(page.getByLabel('Size by')).toHaveValue('betweenness');
  await expect(page.getByLabel('Highlight bridges')).toBeChecked();
  await expect(page.getByLabel('Auto-collapse clusters')).toBeChecked();
  await expect(page.getByLabel('As of date')).toHaveValue('2021-01-01');
  await expect(page.getByLabel('Show superseded ghosts')).not.toBeChecked();
  await expect(page.getByPlaceholder('Filter to a repository or topic…')).toHaveValue('agent-memory');
});

test('a saved code view reloads when only its repository changes', async ({ page }) => {
  await page.route('**/', async route => {
    const response = await route.fetch();
    const html = await response.text();
    await route.fulfill({
      response,
      body: html.replace(
        'data-graph-saved-view="operations" aria-pressed="false">Operations',
        'data-graph-saved-view="custom" aria-pressed="false">Saved custom',
      ),
    });
  });
  await page.addInitScript(() => {
    localStorage.setItem('engraphis-ledger-graph-preferences-v1', JSON.stringify({
      includeCode: true,
      repoFilter: '',
    }));
    localStorage.setItem('engraphis-ledger-graph-custom-view-v1', JSON.stringify({
      preset: 'radial', style: 'galaxy', color: 'community', palette: 'theme',
      flow: true, labels: false, tuning: {}, minDegree: 1, depth: 2,
      showUnlinked: false,
      layers: { temporal: true, entity: true, causal: true, semantic: true, code: true },
      includeCode: true, asOf: '', ghosts: true, size: 'degree', bridges: false,
      collapse: false, repoFilter: 'repo-after',
    }));
  });
  await mockApi(page, {
    workspaces: [{
      name: workspace,
      memories: memories.length,
      repos: ['repo-before', 'repo-after'],
    }],
  });
  await page.goto('/');
  await page.locator('.nav-item[data-view="relations"]').click();
  await revealAdvancedGraphControls(page);
  await expect(page.locator('#graph-count')).toContainText('3 entities');

  const before = page.waitForRequest(request => {
    const url = new URL(request.url());
    return url.pathname === '/api/graph/scene'
      && url.searchParams.get('include_code') === 'true'
      && url.searchParams.get('repo') === 'repo-before';
  });
  await page.locator('#graph-repo-filter').fill('repo-before');
  await before;

  const after = page.waitForRequest(request => {
    const url = new URL(request.url());
    return url.pathname === '/api/graph/scene'
      && url.searchParams.get('include_code') === 'true'
      && url.searchParams.get('repo') === 'repo-after';
  });
  await page.getByRole('button', { name: 'Saved custom' }).click();
  await after;
});

test('themes persist, stay accessible, and the retired Classic URL opens Ledger', async ({ page }) => {
  const errors = browserErrors(page);
  const isAxeStyleProbe = message => (
    message.startsWith('Applying inline style violates')
    && [
      'sha256-47DEQpj8HBSa+/TImW+5JCeuQeRkm5NMpJWZG3hSuFU=',
      'sha256-jtRRMYY2VbEXuBKbHvqM1/fPT8vazFrEooXdvwUK4y8=',
      'sha256-9xjtvxMT1ApHlgn9ohbh2FNfvK5Tqtzy94BjfXBeMSY=',
    ].some(hash => message.includes(hash))
  );
  const analyzeUnderStrictCsp = async builder => {
    const start = errors.length;
    const result = await builder.analyze();
    // axe-core probes colour/visibility with temporary inline style nodes. The product CSP
    // correctly blocks those probes and Chromium reports them as console errors. Playwright
    // delivers console events emitted by the completed analysis before its promise resolves,
    // so no fixed delay is needed here; real application errors remain in the same interval.
    const analyzerErrors = errors.splice(start);
    expect(analyzerErrors.filter(message => !isAxeStyleProbe(message))).toEqual([]);
    return result;
  };
  await mockApi(page);
  await page.goto('/');

  const theme = page.locator('#sidebar-theme-select');
  await expect(page.locator('#theme-select')).toHaveCount(0);
  await expect(page.locator('#dashboard-select')).toHaveCount(0);
  await theme.selectOption('matrix');
  await expect(page.locator('body')).toHaveAttribute('data-theme', 'matrix');
  await page.reload();
  await expect(theme).toHaveValue('matrix');
  await expect(page.locator('body')).toHaveAttribute('data-theme', 'matrix');

  await page.keyboard.press('Tab');
  const focused = page.locator(':focus');
  expect(await focused.evaluate(element => getComputedStyle(element).outlineStyle))
    .not.toBe('none');

  for (const value of ['slate', 'midnight', 'solarized', 'paper', 'sepia', 'matrix']) {
    await theme.selectOption(value);
    await expect(page.locator('body')).toHaveAttribute('data-theme', value);
    const accessibility = await analyzeUnderStrictCsp(new AxeBuilder({ page }));
    expect(accessibility.violations, `${value} theme accessibility`).toEqual([]);
  }

  // A theme chosen in the retired Classic dashboard carries over once.
  await page.evaluate(() => {
    localStorage.removeItem('engraphis-ledger-theme');
    localStorage.setItem('engraphis-theme', 'sepia');
  });
  await page.goto('/classic');
  await expect(page).toHaveURL(/\/$/);
  await expect(page.locator('body')).toHaveAttribute('data-theme', 'sepia');
  await expect(theme).toHaveValue('sepia');
  expect(errors.filter(message => !isAxeStyleProbe(message))).toEqual([]);
});

test('Ledger exposes local LLM setup and extraction controls', async ({ page }) => {
  await mockApi(page);
  await page.goto('/');
  await page.getByRole('button', { name: 'Settings' }).click();
  await page.getByRole('tab', { name: 'Preferences' }).click();

  await expect(page.getByRole('heading', { name: 'Connect an LLM' })).toBeVisible();
  await expect(page.getByText('not configured', { exact: true })).toBeVisible();
  const provider = page.getByRole('combobox', { name: 'Provider' });
  const model = page.getByRole('combobox', { name: 'Model' });
  await expect(provider).toHaveValue('openai');
  await expect(model).toHaveValue('gpt-4o-mini');
  await expect(page.getByLabel('Owner-private config.env setup')).toHaveValue(/ENGRAPHIS_LLM_PROVIDER=openai/);
  await expect(page.locator('#llm-connection').getByRole('button', { name: 'Turn on' })).toBeDisabled();
  await expect(page.locator('#llm-connection').getByRole('button', { name: 'Turn off' })).toBeDisabled();

  await provider.selectOption('anthropic');
  await expect(model).toHaveValue('claude-sonnet-5-5');
  await expect(page.getByLabel('Owner-private config.env setup')).toHaveValue(/ENGRAPHIS_LLM_PROVIDER=anthropic/);
  await page.getByRole('button', { name: 'Test connection' }).click();
  await expect(page.locator('#llm-test-result')).toContainText('No API key configured');
});

test('Ledger applies the configured LLM extraction toggle', async ({ page }) => {
  const requests = await mockApi(page, { llmStatus: {
    configured: true,
    key_set: true,
    provider: 'openai',
    model: 'gpt-4o-mini',
    extractor: 'none',
    extractor_enabled: false,
    retention_supervisor: 'llm',
    default_models: { openai: 'gpt-4o-mini' },
  } });
  await page.goto('/');
  await page.getByRole('button', { name: 'Settings' }).click();
  await page.getByRole('tab', { name: 'Preferences' }).click();

  const turnOn = page.locator('#llm-connection').getByRole('button', { name: 'Turn on' });
  await expect(turnOn).toBeEnabled();
  await expect(page.getByText(/Retention supervision is ON/)).toBeVisible();
  await expect(page.getByText(/bounded excerpt/)).toBeVisible();
  await turnOn.click();
  await answerActionDialog(page, {
    expectText: ['configured LLM provider', 'provider must read that text'],
  });
  await expect(page.getByText('ON', { exact: true })).toBeVisible();
  await expect(page.locator('#llm-connection').getByRole('button', { name: 'Turn off' })).toBeEnabled();

  await page.locator('#llm-connection').getByRole('button', { name: 'Turn off' }).click();
  await expect(page.getByText('OFF', { exact: true })).toBeVisible();
  await expect(page.getByText(/Retention supervision is ON/)).toBeVisible();
  await expect(turnOn).toBeEnabled();
  expect(requests.details.filter(({ path, method }) => (
    path === '/llm/extractor' && method === 'POST'
  ))).toHaveLength(2);
});

test('Ledger gives active Pro members direct Cloud access and saves hosted policy changes', async ({ page }) => {
  const errors = browserErrors(page);
  const activePro = {
    ...license(),
    plan: 'pro',
    features: ['cloud_sync', 'analytics', 'automation'],
    cloud_access_active: true,
    access_state: 'active',
    plan_source: 'cloud',
    trial: { used: true, active: false, available: false, trial_days: 7 },
  };
  const requests = await mockApi(page, {
    license: activePro,
    automationPolicy: {
      enabled: true,
      cadence_hours: 24,
      dream: true,
      dream_min_new: 25,
      dream_idle_minutes: 15,
      infer: false,
      last_run: Date.now() / 1000,
    },
  });
  await page.goto('/');

  await expect(page.locator('#plan-badge')).toHaveCount(1);
  await expect(page.locator('#sidebar-pro-cta')).toHaveText('Open Engraphis Cloud');
  await expect(page.locator('#sidebar-pro-cta')).toHaveAttribute(
    'href',
    'https://cloud.engraphis.test/account?utm_source=engraphis&utm_medium=product&utm_campaign=pro_conversion&utm_content=sidebar',
  );
  await expect(page.locator('#plan-badge')).toHaveText('PRO');

  await page.getByRole('button', { name: 'Settings' }).click();
  await page.getByRole('tab', { name: 'Preferences' }).click();
  const cloudSettings = page.locator('#cloud-account-settings');
  await expect(cloudSettings.getByRole('link', { name: 'Open Engraphis Cloud' })).toHaveAttribute(
    'href',
    'https://cloud.engraphis.test/account?utm_source=engraphis&utm_medium=product&utm_campaign=pro_conversion&utm_content=settings',
  );

  await page.getByRole('tab', { name: 'Automation' }).click();
  await expect(page.getByRole('checkbox', { name: 'Enable hosted maintenance' })).toBeChecked();
  await page.getByRole('spinbutton', { name: 'Run every (hours)' }).fill('12');
  await page.getByRole('button', { name: 'Save & send policy to Cloud' }).click();
  await expect(page.locator('#action-dialog')).not.toContainText('Privacy, by design.');
  await answerActionDialog(page, {
    expectText: [
      'Cloud Sync encrypts eligible shared-workspace changes end-to-end',
      'Engraphis Cloud cannot read their contents',
      'Engraphis will submit a bounded snapshot',
      'normal and sensitive memory content to Cloud for managed compute',
    ],
  });
  await expect.poll(() => requests.automationPolicies.length).toBe(1);
  expect(requests.details.filter(({ path, method }) => (
    path === '/automation' && method === 'POST'
  ))).toHaveLength(1);
  expect(requests.automationPolicies[0]).toEqual({
    enabled: true,
    cadence_hours: 12,
    dream_enabled: true,
    dream_min_new: 25,
    dream_idle_minutes: 15,
    infer: false,
  });
  await expect(page.getByRole('spinbutton', { name: 'Run every (hours)' })).toHaveValue('12');
  expect(errors).toEqual([]);
});

test('Ledger names the days remaining in a live trial', async ({ page }) => {
  const live = license();
  live.plan = 'pro';
  live.access_state = 'trial';
  live.is_trial = true;
  live.cloud_access_active = true;
  live.plan_source = 'session';
  live.trial = {
    ...live.trial,
    active: true,
    available: false,
    used: false,
    ends_at: Date.now() / 1000 + 2.5 * 86_400,
  };
  await mockApi(page, { license: live });
  await page.goto('/');
  await page.getByRole('button', { name: 'Settings' }).click();
  await page.getByRole('tab', { name: 'Plans & billing' }).click();

  await expect(page.locator('#license-status-body')).toContainText(
    'Your free trial ends in 3 days',
  );
});

test('Ledger omits unknown Team trial duration from an older license response', async ({ page }) => {
  const legacy = license();
  delete legacy.trial.days_by_plan;
  await mockApi(page, { license: legacy });
  await page.goto('/');
  await page.getByRole('button', { name: 'Settings' }).click();
  await page.getByRole('tab', { name: 'Plans & billing' }).click();
  await expect(page.locator('#plan-cards [data-pro-cta="team"]')).toHaveText('Start Team trial');
  await expect(page.locator('#plan-cards [data-pro-cta="pro"]')).toHaveText('Start 7-day Pro trial');
  await expect(page.locator('#plan-cards [data-pro-cta="team"]')).toHaveAttribute('href', /trial=team/);
});

test('billing cadence selects the exact Pro and Team checkout target', async ({ page }) => {
  await mockApi(page);
  await page.goto('/');
  await expect(page.locator('#plan-badge')).toHaveCount(1);
  await expect(page.locator('#sidebar-pro-cta')).toHaveText('Start 7-day Pro trial');
  await expect(page.locator('#sidebar-pro-cta')).toHaveAttribute(
    'href',
    'https://cloud.engraphis.test/account?plan=pro&interval=monthly&trial=pro&utm_source=engraphis&utm_medium=product&utm_campaign=pro_conversion&utm_content=sidebar#billing',
  );
  await page.getByRole('button', { name: 'Settings' }).click();
  await page.getByRole('tab', { name: 'Analytics' }).click();
  await expect(page.locator('#analytics-pro-cta')).toHaveText('Start 7-day Pro trial');
  await expect(page.locator('#analytics-pro-cta')).toHaveAttribute(
    'href',
    'https://cloud.engraphis.test/account?plan=pro&interval=monthly&trial=pro&utm_source=engraphis&utm_medium=product&utm_campaign=pro_conversion&utm_content=analytics#billing',
  );
  await page.getByRole('tab', { name: 'Automation' }).click();
  await expect(page.locator('#automation-pro-cta')).toHaveText('Start 7-day Pro trial');
  await expect(page.locator('#automation-pro-cta')).toHaveAttribute(
    'href',
    'https://cloud.engraphis.test/account?plan=pro&interval=monthly&trial=pro&utm_source=engraphis&utm_medium=product&utm_campaign=pro_conversion&utm_content=automation#billing',
  );
  await page.getByRole('tab', { name: 'Plans & billing' }).click();
  await expect(page.locator('.plan-card.featured .plan-support')).toContainText(
    'Support continued Engraphis development with Pro.',
  );
  await expect(page.locator('.plan-card.featured .plan-benefits')).toContainText(
    'Cloud Sync, Analytics, Auto Consolidation, and Auto Dreaming',
  );
  await expect(page.locator('.plan-card.featured .plan-benefit-list')).toContainText(
    'Included Managed AI LLM: up to 100 calls per person per day',
  );
  await expect(page.locator('.plan-card.featured .plan-benefit-list')).toContainText(
    'Managed Jev decisions: up to 250 calls per person per day',
  );
  await expect(page.locator('#cloud-allowances-card')).toContainText('Included AI Memory Intelligence');
  await expect(page.locator('.comparison-table')).toContainText('Included Managed AI LLM');
  await expect(page.locator('.comparison-table')).toContainText('Managed Jev decisions');
  await expect(page.locator('#manage-plans-panel')).not.toContainText(/openrouter/i);

  const pro = page.locator('#plan-cards [data-pro-cta="pro"]');
  const team = page.locator('#plan-cards [data-pro-cta="team"]');
  await expect(pro).toHaveText('Start 7-day Pro trial');
  await expect(team).toHaveText('Start 14-day Team trial');
  await expect(pro).toHaveAttribute(
    'href',
    'https://cloud.engraphis.test/account?plan=pro&interval=monthly&trial=pro&utm_source=engraphis&utm_medium=product&utm_campaign=pro_conversion&utm_content=plans#billing',
  );
  await expect(team).toHaveAttribute(
    'href',
    'https://cloud.engraphis.test/account?plan=team&interval=monthly&trial=team&utm_source=engraphis&utm_medium=product&utm_campaign=pro_conversion&utm_content=plans#billing',
  );

  await page.getByRole('combobox', { name: 'Billing' }).selectOption('annual');
  await expect(pro).toHaveAttribute(
    'href',
    'https://cloud.engraphis.test/account?plan=pro&interval=annual&trial=pro&utm_source=engraphis&utm_medium=product&utm_campaign=pro_conversion&utm_content=plans#billing',
  );
  await expect(team).toHaveAttribute(
    'href',
    'https://cloud.engraphis.test/account?plan=team&interval=annual&trial=team&utm_source=engraphis&utm_medium=product&utm_campaign=pro_conversion&utm_content=plans#billing',
  );
});

test('overview→Every-node readiness failure preserves the committed overview renderer and re-enables controls', async ({ page }) => {
  const pageErrors = [];
  page.on('pageerror', error => pageErrors.push(String(error)));
  await page.addInitScript(() => {
    const nativeSetTimeout = window.setTimeout.bind(window);
    window.setTimeout = (callback, delay, ...args) => {
      if (delay === 90_000) return nativeSetTimeout(callback, 120, ...args);
      return nativeSetTimeout(callback, delay, ...args);
    };
  });
  await mockApi(page);
  await page.route('**/v2-assets/engraphis-graph-every.js*', async route => {
    return route.fulfill({
      status: 200,
      contentType: 'application/javascript',
      body: 'window.__brokenAllAsset = true;',
    });
  });
  await page.goto('/');
  await page.locator('.nav-item[data-view="relations"]').click();
  await revealAdvancedGraphControls(page);
  await expect(page.locator('#graph-count')).toContainText('entities');
  await expect(page.locator('[data-graph-preset-choice="every"]')).toHaveAttribute('aria-pressed', 'false');

  await page.locator('[data-graph-preset-choice="every"]').click();
  await expect(page.locator('#graph-empty')).toContainText('did not register', { timeout: 10_000 });

  // Committed mode reverted to overview: aria-pressed survives
  await expect(page.locator('[data-graph-preset-choice="every"]')).toHaveAttribute('aria-pressed', 'false');
  // Controls re-enabled
  await expect(page.locator('[data-graph-preset-choice="every"]')).toBeEnabled();
  await expect(page.locator('#graph-canvas')).toHaveAttribute('aria-busy', 'false');
  // Candidate alone is destroyed — no orphan host in the DOM
  await expect(page.locator('.graph-canvas-candidate')).toHaveCount(0);
  // Old renderer data survives: count still reflects the overview dataset
  await expect(page.locator('#graph-count')).toContainText('entities');
  expect(pageErrors).toEqual([]);
});

test('Every-node→quality readiness failure preserves the committed renderer and re-enables controls', async ({ page }) => {
  await mockApi(page);
  await page.goto('/');
  await page.locator('.nav-item[data-view="relations"]').click();
  await revealAdvancedGraphControls(page);
  await expect(page.locator('#graph-count')).toContainText('entities');

  // Enter all mode successfully first
  await page.locator('[data-graph-preset-choice="every"]').click();
  await expect(page.locator('[data-graph-preset-choice="every"]')).toHaveAttribute('aria-pressed', 'true');
  await expect(page.locator('#graph-count')).toContainText('entities');

  // Shorten the quality timeout after page load, before the failing transition
  await page.evaluate(() => {
    const nativeSetTimeout = window.setTimeout.bind(window);
    window.setTimeout = (callback, delay, ...args) => {
      if (delay === 60_000) return nativeSetTimeout(callback, 120, ...args);
      return nativeSetTimeout(callback, delay, ...args);
    };
  });
  // Block quality API responses so the timeout fires before data arrives
  await page.route('**/api/graph/scene**', async route => {
    const url = new URL(route.request().url());
    if (url.searchParams.get('presentation') === 'quality') {
      await new Promise(() => {});
      return;
    }
    return route.fallback();
  });

  await page.locator('[data-graph-preset-choice="every"]').click();
  await expect(page.locator('#graph-empty')).toContainText('timed out', { timeout: 10_000 });

  // Committed mode stays at full (all-node): aria-pressed survives
  await expect(page.locator('[data-graph-preset-choice="every"]')).toHaveAttribute('aria-pressed', 'true');
  // Controls re-enabled
  await expect(page.locator('[data-graph-preset-choice="every"]')).toBeEnabled();
  await expect(page.locator('#graph-canvas')).toHaveAttribute('aria-busy', 'false');
  // Candidate alone is destroyed
  await expect(page.locator('.graph-canvas-candidate')).toHaveCount(0);
  // Old renderer data survives
  await expect(page.locator('#graph-count')).toContainText('entities');
});

test('successful retry after readiness failure commits exactly one new renderer', async ({ page }) => {
  await page.addInitScript(() => {
    const nativeSetTimeout = window.setTimeout.bind(window);
    window.setTimeout = (callback, delay, ...args) => {
      if (delay === 90_000) return nativeSetTimeout(callback, 120, ...args);
      return nativeSetTimeout(callback, delay, ...args);
    };
  });
  await mockApi(page);
  let allAssetAttempts = 0;
  await page.route('**/v2-assets/engraphis-graph-every.js*', async route => {
    allAssetAttempts += 1;
    if (allAssetAttempts === 1) {
      return route.fulfill({
        status: 200,
        contentType: 'application/javascript',
        body: 'window.__brokenAllAsset = true;',
      });
    }
    return route.fallback();
  });
  await page.goto('/');
  await page.locator('.nav-item[data-view="relations"]').click();
  await revealAdvancedGraphControls(page);
  await expect(page.locator('#graph-count')).toContainText('entities');

  // First attempt fails; mode reverts to overview
  await page.locator('[data-graph-preset-choice="every"]').click();
  await expect(page.locator('#graph-empty')).toContainText('did not register', { timeout: 10_000 });
  await expect(page.locator('[data-graph-preset-choice="every"]')).toHaveAttribute('aria-pressed', 'false');

  // Retry by toggling again — second asset load succeeds and commits
  await page.locator('[data-graph-preset-choice="every"]').click();
  await expect(page.locator('[data-graph-preset-choice="every"]')).toHaveAttribute('aria-pressed', 'true', { timeout: 15_000 });
  await expect(page.locator('#graph-canvas')).toHaveAttribute('aria-busy', 'false');
  await expect(page.locator('.graph-canvas-candidate')).toHaveCount(0);
  await expect(page.locator('#graph-count')).toContainText('entities');
  expect(allAssetAttempts).toBe(2);
});

test('renderer construction failure removes its candidate host', async ({ page }) => {
  await mockApi(page);
  await page.goto('/');
  await page.locator('.nav-item[data-view="relations"]').click();
  await revealAdvancedGraphControls(page);
  await expect(page.locator('#graph-count')).toContainText('entities');

  await page.waitForFunction(() => typeof (window.EngraphisGraph || {}).create === 'function');
  await page.evaluate(() => {
    window.EngraphisGraph.create = () => {
      throw new Error('renderer construction failed');
    };
  });
  await page.getByRole('button', { name: 'Reload data' }).click();
  await expect(page.locator('#graph-empty')).toContainText('renderer construction failed', { timeout: 10_000 });
  await expect(page.locator('.graph-canvas-candidate')).toHaveCount(0);
  await expect(page.locator('#graph-count')).toContainText('entities');
});

// ── Capabilities carried over from the retired Classic dashboard ────────────────────────

const fulfillJson = (route, body) => route.fulfill({
  status: 200, contentType: 'application/json', body: JSON.stringify(body),
});

test('Explore explains its colours and lists every entity and relation for keyboard users', async ({ page }) => {
  const errors = browserErrors(page);
  await mockApi(page);
  await page.goto('/');
  await page.locator('.nav-item[data-view="relations"]').click();
  await expect(page.locator('#graph-canvas canvas').first()).toBeAttached({ timeout: 20_000 });

  const legend = page.locator('#graph-legend');
  const rows = page.locator('#graph-legend-list li');
  await expect(legend).toBeVisible();
  await expect(page.locator('#graph-legend-title')).toHaveText('Clusters');
  await expect(rows.first().locator('svg circle')).toHaveAttribute('fill', /^#[0-9a-f]{6}$/i);

  await revealAdvancedGraphControls(page);
  await page.locator('[data-graph-color-choice="type"]').click();
  await expect(page.locator('#graph-legend-title')).toHaveText('Entity types');
  await expect(rows.first()).toContainText('Person or concept');
  await page.getByLabel('Colour for Person or concept nodes').fill('#ff8800');
  await expect(page.locator('[data-graph-palette-choice="custom"]')).toHaveAttribute('aria-pressed', 'true');
  await expect(rows.first().locator('svg circle')).toHaveAttribute('fill', '#ff8800');
  await page.locator('#graph-reset-colors').click();
  await expect(page.locator('[data-graph-palette-choice="theme"]')).toHaveAttribute('aria-pressed', 'true');
  await expect(rows.first().locator('svg circle')).not.toHaveAttribute('fill', '#ff8800');
  await page.locator('[data-graph-color-choice="connections"]').click();
  await expect(page.locator('#graph-legend-title')).toHaveText('Connections');
  await expect(legend).toContainText('Most connected');

  // The canvas steps through entities, most related first, and says where it is.
  await page.locator('#graph-canvas').focus();
  await page.keyboard.press('ArrowDown');
  await expect(page.locator('#graph-keyboard-status')).toContainText('Engraphis, 1 relation, 1 of 3');
  await page.keyboard.press('ArrowDown');
  await expect(page.locator('#graph-keyboard-status')).toContainText('Postgres, 1 relation, 2 of 3');
  await page.keyboard.press('End');
  await expect(page.locator('#graph-keyboard-status')).toContainText('Unlinked Note, 0 relations, 3 of 3');
  await page.keyboard.press('Escape');
  await expect(page.locator('#graph-keyboard-status')).toHaveText('Selection cleared.');

  // Analyse lists the same entities and relations as ordinary, filterable buttons.
  await page.getByRole('tab', { name: 'Analyse' }).click();
  const entities = page.locator('#graph-entity-list button.graph-explorer-item');
  await expect(entities).toHaveCount(3);
  const relation = page.locator('#graph-relation-list .graph-relation-row');
  await expect(relation).toHaveCount(1);
  await expect(relation.getByRole('button', { name: 'Engraphis' })).toBeEnabled();
  await expect(relation.getByRole('button', { name: 'Postgres' })).toBeEnabled();
  await page.locator('#graph-explorer-filter').fill('postgres');
  await expect(entities).toHaveCount(1);
  await expect(entities.first()).toContainText('Postgres');
  expect(errors).toEqual([]);
});

test('relation pagination focuses the first newly revealed row', async ({ page }) => {
  const nodes = Array.from({ length: 82 }, (_, i) => ({
    id: `node-${i}`, label: `Node ${i}`, type: 'concept',
  }));
  const edges = nodes.slice(1).map(node => ({
    source: nodes[0].id, target: node.id, label: 'related', layer: 'semantic',
  }));
  await mockApi(page, { graphScene: { nodes, edges, meta: { total_nodes: 82, total_edges: 81 } } });
  await page.goto('/');
  await expect(page.locator('#connection-status')).toContainText('Local engine connected');
  await page.locator('.nav-item[data-view="relations"]').click();
  await expect(page.locator('#graph-canvas')).toHaveAttribute('aria-busy', 'false');
  await page.getByRole('tab', { name: 'Analyse' }).click();
  const rows = page.locator('#graph-relation-list .graph-relation-row');
  await expect(rows).toHaveCount(40);
  await page.getByRole('button', { name: 'Show 40 more relations', exact: true }).click();
  await expect(rows).toHaveCount(80);
  await expect(rows.nth(40).locator('button').first()).toBeFocused();
  await page.getByRole('button', { name: 'Show 1 more relations', exact: true }).click();
  await expect(rows).toHaveCount(81);
  await expect(rows.nth(80).locator('button').first()).toBeFocused();
});

for (const every of [false, true]) {
  test(`Explore keeps accessible navigation within the ${every ? 'Every-node' : 'overview'} scope`, async ({ page }) => {
    const errors = browserErrors(page);
    await page.addInitScript(() => {
      for (const name of ['EngraphisGraph', 'EngraphisEveryGraph']) {
        let factory;
        Object.defineProperty(window, name, {
          configurable: true,
          get: () => factory,
          set: value => {
            factory = { ...value, create: (...args) => {
              const engine = value.create(...args);
              window.__scopeEngine = engine;
              return engine;
            } };
          },
        });
      }
      // Preview has no authoritative degrees. Ready must refresh the committed explorer,
      // even when it arrives after the user can already see the progressive canvas.
      const NativeWorker = window.Worker;
      window.Worker = class extends NativeWorker {
        set onmessage(callback) {
          super.onmessage = callback && (event => {
            if (event.data.type === 'ready') {
              window.setTimeout(() => callback.call(this, event), 200);
            } else callback.call(this, event);
          });
        }
      };
    });
    await mockApi(page, { graphScene: {
      nodes: [
        { id: 'hub', label: 'Hub', type: 'artifact' },
        { id: 'leaf-a', label: 'Leaf A', type: 'technology' },
        { id: 'leaf-b', label: 'Leaf B', type: 'technology' },
        { id: 'free', label: 'Free', type: 'concept' },
      ],
      edges: [
        { source: 'hub', target: 'leaf-a', label: 'uses', layer: 'semantic' },
        { source: 'hub', target: 'leaf-b', label: 'mentions', layer: 'entity' },
      ],
      meta: { total_nodes: 4, total_edges: 2 },
    } });
    await page.goto('/');
    await expect(page.locator('#connection-status')).toContainText('Local engine connected');
    await page.locator('.nav-item[data-view="relations"]').click();
    await revealAdvancedGraphControls(page);
    await expect(page.locator('#graph-canvas')).toHaveAttribute('aria-busy', 'false');
    if (every) {
      await page.locator('[data-graph-preset-choice="every"]').click();
      await expect(page.locator('#graph-mode')).toContainText('All nodes');
      await expect(page.locator('#graph-canvas')).toHaveAttribute('aria-busy', 'false');
    }
    await page.getByRole('tab', { name: 'Analyse' }).click();
    const entities = page.locator('#graph-entity-list button.graph-explorer-item');
    const relations = page.locator('#graph-relation-list .graph-relation-row');
    await expect(entities).toHaveCount(4);
    await expect(relations).toHaveCount(2);
    await page.getByRole('tab', { name: 'Explore' }).click();
    await page.locator('[data-graph-color-choice="type"]').click();
    await expect(page.locator('#graph-legend-list li')).toHaveCount(3);
    await page.getByRole('tab', { name: 'Analyse' }).click();

    await page.locator('#graph-min-degree').fill('2');
    await expect(entities).toHaveCount(2);
    expect(await entities.evaluateAll(items => items.map(item => item.dataset.entity).sort()))
      .toEqual(['free', 'hub']);
    await expect(page.locator('#graph-legend-list li')).toHaveCount(2);
    await expect(page.locator('#graph-legend-list')).not.toContainText('technology');
    await page.getByRole('tab', { name: 'Explore' }).click();
    await page.locator('#graph-show-unlinked').click();
    await expect(page.locator('#graph-canvas')).toHaveAttribute('aria-busy', 'false');
    await expect(entities).toHaveCount(1);
    await expect(entities).toHaveAttribute('data-entity', 'hub');
    await expect(page.locator('#graph-legend-list li')).toHaveCount(1);
    await expect(relations).toHaveCount(0);
    await page.getByRole('tab', { name: 'Analyse' }).click();
    await page.locator('#graph-min-degree').fill('3');
    await expect(entities).toHaveCount(0);
    await expect(page.locator('#graph-legend')).toBeHidden();
    await expect(page.locator('#graph-entity-list')).toContainText('No entities are visible in the current graph scope.');
    await page.locator('#graph-min-degree').fill('2');
    await expect(entities).toHaveCount(1);
    await page.getByRole('tab', { name: 'Explore' }).click();
    await page.locator('#graph-canvas').focus();
    await page.keyboard.press('End');
    await expect(page.locator('#graph-keyboard-status')).toContainText('Hub, 0 relations, 1 of 1');
    await page.keyboard.press('Escape');
    await page.getByRole('tab', { name: 'Analyse' }).click();
    await page.locator('#graph-min-degree').fill('1');
    await expect(entities).toHaveCount(3);
    await expect(page.locator('#graph-legend-list li')).toHaveCount(2);
    await expect(relations).toHaveCount(2);

    await page.getByRole('tab', { name: 'Explore' }).click();
    await page.locator('[data-graph-layer="semantic"]').click();
    await expect(relations).toHaveCount(1);
    await expect(relations).toContainText('mentions');
    await page.locator('#graph-canvas').focus();
    await page.keyboard.press('End');
    await expect(page.locator('#graph-keyboard-status')).toContainText('Leaf A, 0 relations, 3 of 3');
    await page.keyboard.press('Enter');
    await expect(page.locator('#graph-connections-dialog')).toBeVisible();
    await expect(page.locator('#graph-connections-meta')).toContainText('0 direct connections');
    await page.keyboard.press('Escape');
    await expect(page.locator('#graph-connections-dialog')).not.toBeVisible();
    await page.locator('[data-graph-layer="semantic"]').click();
    await expect(relations).toHaveCount(2);
    // Restoring a layer changes relation counts/order but retains the selected entity.
    await expect(page.locator('#graph-entity-list [aria-current="true"]')).toHaveAttribute('data-entity', 'leaf-a');
    await page.locator('#graph-canvas').focus();
    await page.keyboard.press('ArrowDown');
    await expect(page.locator('#graph-keyboard-status')).toContainText('Leaf B, 1 relation, 3 of 3');

    const stable = await page.evaluate(() => {
      const engine = window.__scopeEngine;
      const snapshot = engine.visibleData();
      const control = document.querySelector('#graph-entity-list button');
      engine.setSettings({ font: 14 });
      return { snapshot: snapshot === engine.visibleData(), control: control === document.querySelector('#graph-entity-list button') };
    });
    expect(stable).toEqual({ snapshot: true, control: true });
    if (!every) {
      await page.evaluate(() => {
        window.__scopeEngine.clearFocus();
        window.__scopeEngine.setScope({ depth: 1 });
        window.__scopeEngine.focus('leaf-a');
      });
      await expect(entities).toHaveCount(2);
      expect(await entities.evaluateAll(items => items.map(item => item.dataset.entity).sort()))
        .toEqual(['hub', 'leaf-a']);
      await page.locator('#graph-canvas').focus();
      await page.keyboard.press('Escape');
      await expect(entities).toHaveCount(3);
    }
    await page.getByRole('tab', { name: 'Explore' }).click();
    await page.locator('#graph-show-unlinked').click();
    await expect(entities).toHaveCount(4);
    await expect(page.locator('#graph-legend-list li')).toHaveCount(3);
    expect(errors).toEqual([]);
  });
}

test('Activity verifies the receipt chain and says plainly when it cannot', async ({ page }) => {
  const errors = browserErrors(page);
  await mockApi(page);
  let verification = { valid: true, count: 3, head: 'rcpt_0123456789abcdefghijklmnop' };
  await page.route('**/api/receipts/verify**', route => fulfillJson(route, verification));
  await page.goto('/');
  await page.locator('.nav-item[data-view="provenance"]').click();
  await page.getByRole('tab', { name: 'Audit & receipts' }).click();

  const status = page.locator('#receipt-chain-status');
  await expect(status).toHaveAttribute('data-state', 'valid');
  await expect(status).toContainText('Receipt chain verified · 3 receipts');
  await expect(status.locator('code')).toContainText('rcpt_0123');
  verification = { valid: false, count: 3, errors: [{ index: 1 }] };
  await page.locator('#verify-receipts').click();
  await expect(status).toHaveAttribute('data-state', 'invalid');
  await expect(status).toContainText('Receipt chain broken · 3 receipts checked');
  await expect(status).toContainText('first problem at receipt 2');
  // An answer without a verdict is never presented as a verified chain.
  verification = {};
  await page.locator('#verify-receipts').click();
  await expect(status).toHaveAttribute('data-state', 'unknown');
  await expect(status).toContainText('status is unavailable');
  expect(errors).toEqual([]);
});

for (const discard of [false, true]) {
  test(`Renaming an active workspace ${discard ? 'requires consent before discarding' : 'keeps'} a hidden draft`, async ({ page }) => {
    const workspaces = [{ name: workspace, memories: 2 }];
    await mockApi(page, { workspaces });
    let renames = 0;
    await page.route('**/api/workspaces/rename', async route => {
      const body = route.request().postDataJSON();
      renames++;
      workspaces[0].name = body.new_name;
      await fulfillJson(route, body);
    });
    await page.goto('/?view=library');
    await page.locator('#new-memory-button').click();
    await page.locator('#editor-memory-content').fill('Keep this draft unless I consent.');
    await page.locator('.nav-item[data-view="manage"]').click();
    await page.getByRole('button', { name: 'Rename', exact: true }).click();
    const dialog = page.locator('#action-dialog');
    await expect(page.locator('#action-dialog-title')).toContainText('Discard');
    expect(renames).toBe(0);
    await page.locator(discard ? '#action-dialog-submit' : '#action-dialog-cancel').click();
    if (discard) {
      await expect(page.locator('#action-dialog-title')).toHaveText('Rename workspace');
      await answerActionDialog(page, { fields: { value: workspace + '-renamed' } });
      await expect(page.locator('#workspace-select')).toHaveValue(workspace + '-renamed');
      expect(renames).toBe(1);
    } else {
      await expect(dialog).toBeHidden();
      expect(renames).toBe(0);
    }
    await page.locator('.nav-item[data-view="library"]').click();
    if (discard) await expect(page.locator('#memory-editor')).toBeHidden();
    else {
      await expect(page.locator('#memory-editor')).toBeVisible();
      await expect(page.locator('#editor-memory-content')).toHaveValue('Keep this draft unless I consent.');
    }
  });
}

for (const operation of ['merge', 'delete', 'switch']) {
  for (const discard of [false, true]) {
    test(`${operation} from Settings ${discard ? 'requires consent before discarding' : 'keeps'} the active workspace draft`, async ({ page }) => {
      const workspaces = [{ name: workspace, memories: 2 }, { name: 'other', memories: 1 }];
      await mockApi(page, { workspaces });
      let mutations = 0;
      for (const endpoint of ['merge', 'delete']) {
        await page.route(`**/api/workspaces/${endpoint}`, async route => {
          mutations++;
          workspaces.splice(0, 1);
          await fulfillJson(route, { memories_moved: 2, memories_removed: 2 });
        });
      }
      await page.goto('/?view=library');
      await page.locator('#new-memory-button').click();
      await page.locator('#editor-memory-content').fill('Preserve this draft until I consent.');
      await page.locator('.nav-item[data-view="manage"]').click();
      const card = page.locator('.workspace-card').filter({
        has: page.getByRole('heading', { name: operation === 'switch' ? 'other' : `${workspace} active`, exact: true }),
      });
      const label = { merge: 'Merge into…', delete: 'Delete', switch: 'Switch to' }[operation];
      await card.getByRole('button', { name: label, exact: true }).click();
      await expect(page.locator('#action-dialog-title')).toContainText('Discard');
      expect(mutations).toBe(0);
      await page.locator(discard ? '#action-dialog-submit' : '#action-dialog-cancel').click();
      if (discard) {
        if (operation !== 'switch') {
          await expect(page.locator('#action-dialog-title')).toContainText(operation === 'merge' ? 'Merge workspace' : 'Delete workspace');
          await answerActionDialog(page);
        }
        await expect(page.locator('#workspace-select')).toHaveValue('other');
        expect(mutations).toBe(operation === 'switch' ? 0 : 1);
      } else {
        await expect(page.locator('#action-dialog')).toBeHidden();
        await expect(page.locator('#workspace-select')).toHaveValue(workspace);
        expect(mutations).toBe(0);
      }
      await page.locator('.nav-item[data-view="library"]').click();
      if (discard) await expect(page.locator('#memory-editor')).toBeHidden();
      else await expect(page.locator('#editor-memory-content')).toHaveValue('Preserve this draft until I consent.');
    });
  }
}

test('Consolidation refresh preserves a hidden draft', async ({ page }) => {
  await mockApi(page);
  await page.route('**/api/consolidate', route => fulfillJson(route, { reinforced: 2 }));
  await page.goto('/?view=library');
  await page.locator('#new-memory-button').click();
  await page.locator('#editor-memory-content').fill('Maintenance must keep this draft.');
  await page.locator('.nav-item[data-view="manage"]').click();
  await page.locator('#manage-consolidate-tab').click();
  await page.locator('#consolidate-form button[type="submit"]').click();
  await expect(page.locator('#consolidate-commit')).toBeEnabled();
  await page.locator('#consolidate-commit').click();
  await answerActionDialog(page);
  await expect(page.locator('#consolidate-result')).toContainText('Consolidation committed');
  await page.locator('.nav-item[data-view="library"]').click();
  await expect(page.locator('#memory-editor')).toBeVisible();
  await expect(page.locator('#editor-memory-content')).toHaveValue('Maintenance must keep this draft.');
});

for (const operation of ['rename', 'merge', 'delete']) {
  test(`pending ${operation} locks its workspace and preserves a newer workspace draft`, async ({ page }) => {
    const workspaces = [{ name: workspace, memories: 2 }, { name: 'other', memories: 1 }];
    await mockApi(page, { workspaces });
    let release, started = false;
    const pending = new Promise(resolve => { release = resolve; });
    const completed = page.waitForResponse(response => response.url().endsWith(`/api/workspaces/${operation}`));
    await page.route(`**/api/workspaces/${operation}`, async route => {
      started = true;
      await pending;
      if (operation === 'rename') workspaces[0].name = workspace + '-renamed';
      else workspaces.splice(0, 1);
      await fulfillJson(route, { memories_moved: 2, memories_removed: 2 });
    });
    try {
      await page.goto('/?view=manage');
      const card = page.locator('.workspace-card').filter({
        has: page.getByRole('heading', { name: `${workspace} active`, exact: true }),
      });
      await card.getByRole('button', { name: { rename: 'Rename', merge: 'Merge into…', delete: 'Delete' }[operation], exact: true }).click();
      await answerActionDialog(page, operation === 'rename' ? { fields: { value: workspace + '-renamed' } } : {});
      await expect.poll(() => started).toBe(true);
      await page.locator('.nav-item[data-view="library"]').click();
      await expect(page.locator('#new-memory-button')).toBeDisabled();
      await page.locator('#workspace-select').selectOption('other');
      await expect(page.locator('#new-memory-button')).toBeEnabled();
      await page.locator('#new-memory-button').click();
      await page.locator('#editor-memory-content').fill('Keep the newer workspace draft.');
      release();
      await (await completed).finished();
      await expect(page.locator('#workspace-select option[value="' + workspace + '"]')).toHaveCount(0);
      await expect(page.locator('#workspace-select')).toHaveValue('other');
      await expect(page.locator('#memory-editor')).toBeVisible();
      await expect(page.locator('#editor-memory-content')).toHaveValue('Keep the newer workspace draft.');
      await expect(page.locator('#new-memory-button')).toBeEnabled();
    } finally { release(); }
  });
}

for (const operation of ['rename', 'merge', 'delete']) {
  test(`successful ${operation} retains the confirmed owner when bootstrap fails`, async ({ page }) => {
    const workspaces = [{ name: workspace, memories: 2 }, { name: 'other', memories: 1 }];
    await mockApi(page, { workspaces });
    let failRefresh = false;
    await page.route(`**/api/workspaces/${operation}`, async route => {
      if (operation === 'rename') workspaces[0].name = workspace + '-renamed';
      else workspaces.splice(0, 1);
      failRefresh = true;
      await fulfillJson(route, { memories_moved: 2, memories_removed: 2 });
    });
    await page.route('**/api/bootstrap*', async route => {
      if (failRefresh) return route.fulfill({ status: 503, json: { detail: 'Workspace list unavailable' } });
      await route.fallback();
    });
    await page.goto('/?view=manage');
    await page.locator('.workspace-card').filter({
      has: page.getByRole('heading', { name: `${workspace} active`, exact: true }),
    }).getByRole('button', { name: { rename: 'Rename', merge: 'Merge into…', delete: 'Delete' }[operation], exact: true }).click();
    await answerActionDialog(page, operation === 'rename' ? { fields: { value: workspace + '-renamed' } } : {});
    await expect(page.locator('#notice-banner')).toContainText('workspace list could not be refreshed');
    const owner = operation === 'rename' ? workspace + '-renamed' : 'other';
    await expect(page.locator('#workspace-select')).toHaveValue(owner);
    await expect(page.locator('#workspace-select option[value="' + workspace + '"]')).toHaveCount(0);
    await page.locator('.nav-item[data-view="library"]').click();
    await page.locator('#new-memory-button').click();
    await expect(page.locator('#editor-scope-note')).toContainText('Workspace: ' + owner);
  });
}

test('deleting the last workspace clears the approved editor and loaded records', async ({ page }) => {
  const workspaces = [{ name: workspace, memories: 2 }];
  await mockApi(page, { workspaces });
  await page.route('**/api/workspaces/delete', async route => {
    workspaces.length = 0;
    await fulfillJson(route, { memories_removed: 2 });
  });
  await page.goto('/?view=library');
  await expect(page.locator('#library-list [data-memory-id]')).toHaveCount(2);
  await page.locator('#new-memory-button').click();
  await page.locator('#editor-memory-content').fill('Discard only with my consent.');
  await page.locator('.nav-item[data-view="manage"]').click();
  await page.getByRole('button', { name: 'Delete', exact: true }).click();
  await page.locator('#action-dialog-submit').click();
  await expect(page.locator('#action-dialog-title')).toHaveText('Delete workspace permanently');
  await answerActionDialog(page);
  await expect(page.locator('#workspace-select')).toBeDisabled();
  await page.locator('.nav-item[data-view="library"]').click();
  await expect(page.locator('#memory-editor')).toBeHidden();
  await expect(page.locator('#library-list [data-memory-id]')).toHaveCount(0);
  await expect(page.locator('#new-memory-button')).toBeDisabled();
});

test('a delayed copy bootstrap respects newer workspace navigation', async ({ page }) => {
  const workspaces = [{ name: workspace, memories: 2 }, { name: 'other', memories: 1 }];
  await mockApi(page, { workspaces });
  let release, hold = false, started = false;
  const pending = new Promise(resolve => { release = resolve; });
  await page.route('**/api/workspaces/copy', async route => {
    workspaces.push({ name: workspace + '-copy', memories: 2 });
    hold = true;
    await fulfillJson(route, { workspace: workspace + '-copy', memories_copied: 2 });
  });
  await page.route('**/api/bootstrap*', async route => {
    if (hold) { started = true; await pending; }
    await route.fallback();
  });
  try {
    await page.goto('/?view=manage');
    await page.locator('.workspace-card').filter({
      has: page.getByRole('heading', { name: `${workspace} active`, exact: true }),
    }).getByRole('button', { name: 'Copy', exact: true }).click();
    await expect.poll(() => started).toBe(true);
    await page.locator('#workspace-select').selectOption('other');
    release();
    await expect(page.locator('#workspace-select option')).toHaveCount(3);
    await expect(page.locator('#workspace-select')).toHaveValue('other');
  } finally { release(); }
});

for (const failed of [false, true]) {
  test(`a late ${failed ? 'failed' : 'successful'} consolidation preview cannot replace a newer review after a scope round trip`, async ({ page }) => {
    await mockApi(page, { workspaces: [{ name: workspace, memories: 2 }, { name: 'other', memories: 1 }] });
    let release, oldRequest, requests = 0;
    const pending = new Promise(resolve => { release = resolve; });
    const oldResponse = page.waitForResponse(response => response.request() === oldRequest);
    await page.route('**/api/consolidate', async route => {
      requests++;
      if (requests === 1) {
        oldRequest = route.request();
        await pending;
        if (failed) return route.fulfill({ status: 503, json: { detail: 'Old preview failed' } });
        return fulfillJson(route, { fixture: 'stale preview' });
      }
      await fulfillJson(route, { fixture: 'current preview' });
    });
    try {
      await page.goto('/?view=manage');
      await page.locator('#manage-consolidate-tab').click();
      await page.locator('#consolidate-form button[type="submit"]').click();
      await expect.poll(() => requests).toBe(1);
      await page.locator('#workspace-select').selectOption('other');
      await page.locator('#workspace-select').selectOption(workspace);
      await page.locator('#consolidate-form button[type="submit"]').click();
      await expect(page.locator('#consolidate-result')).toContainText('current preview');
      release();
      await (await oldResponse).finished();
      await page.evaluate(() => new Promise(resolve => requestAnimationFrame(() => requestAnimationFrame(resolve))));
      await expect(page.locator('#consolidate-result')).toContainText('current preview');
      await expect(page.locator('#consolidate-commit')).toBeEnabled();
    } finally { release(); }
  });
}

test('a late consolidation commit cannot refresh a newer workspace draft', async ({ page }) => {
  await mockApi(page, { workspaces: [{ name: workspace, memories: 2 }, { name: 'other', memories: 1 }] });
  let release, started = false;
  const pending = new Promise(resolve => { release = resolve; });
  const completed = page.waitForResponse(response => response.url().endsWith('/api/consolidate') && !response.request().postDataJSON().dry_run);
  await page.route('**/api/consolidate', async route => {
    if (!route.request().postDataJSON().dry_run) { started = true; await pending; }
    await fulfillJson(route, { reinforced: 2 });
  });
  try {
    await page.goto('/?view=manage');
    await page.locator('#manage-consolidate-tab').click();
    await page.locator('#consolidate-form button[type="submit"]').click();
    await expect(page.locator('#consolidate-commit')).toBeEnabled();
    await page.locator('#consolidate-commit').click();
    await answerActionDialog(page);
    await expect.poll(() => started).toBe(true);
    await page.locator('#workspace-select').selectOption('other');
    await page.locator('.nav-item[data-view="library"]').click();
    await page.locator('#new-memory-button').click();
    await page.locator('#editor-memory-content').fill('Do not refresh this newer workspace editor.');
    release();
    await (await completed).finished();
    await page.evaluate(() => new Promise(resolve => requestAnimationFrame(() => requestAnimationFrame(resolve))));
    await expect(page.locator('#workspace-select')).toHaveValue('other');
    await expect(page.locator('#editor-memory-content')).toHaveValue('Do not refresh this newer workspace editor.');
    await expect(page.locator('#memory-editor')).toBeVisible();
  } finally { release(); }
});

test('Copying a workspace refreshes its list without clearing a hidden draft', async ({ page }) => {
  const workspaces = [{ name: workspace, memories: 2 }];
  await mockApi(page, { workspaces });
  await page.route('**/api/workspaces/copy', async route => {
    workspaces.push({ name: workspace + '-copy', memories: 2 });
    await fulfillJson(route, { workspace: workspace + '-copy', memories_copied: 2 });
  });
  await page.goto('/?view=library');
  await page.locator('#new-memory-button').click();
  await page.locator('#editor-memory-content').fill('Preserve the original workspace draft.');
  await page.locator('.nav-item[data-view="manage"]').click();
  await page.getByRole('button', { name: 'Copy', exact: true }).click();
  await expect(page.locator('#workspace-select option')).toHaveCount(2);
  await expect(page.locator('#workspace-select')).toHaveValue(workspace);
  await page.locator('.nav-item[data-view="library"]').click();
  await expect(page.locator('#memory-editor')).toBeVisible();
  await expect(page.locator('#editor-memory-content')).toHaveValue('Preserve the original workspace draft.');
});

for (const pendingSave of [false, true]) {
  test(`Saving a workspace description preserves ${pendingSave ? 'a pending save' : 'an unsaved draft'} across navigation`, async ({ page }) => {
    const errors = browserErrors(page);
    const workspaces = [{ name: workspace, memories: 2, description: 'Original description' }];
    await mockApi(page, { workspaces });
    let releaseSave;
    const savePending = new Promise(resolve => { releaseSave = resolve; });
    let saveStarted = false;
    await page.route('**/api/remember', async route => {
      saveStarted = true;
      await savePending;
      await route.fulfill({ status: 503, json: { detail: 'Save unavailable' } });
    });
    await page.route('**/api/workspaces/describe', async route => {
      const body = route.request().postDataJSON();
      workspaces[0].description = body.description;
      await fulfillJson(route, body);
    });
    try {
      await page.goto('/?view=library');
      await page.locator('#new-memory-button').click();
      await page.locator('#editor-memory-title').fill('Keep my hidden draft');
      await page.locator('#editor-memory-content').fill('Editing metadata must preserve this text.');
      if (pendingSave) {
        await page.locator('#memory-editor button[type="submit"]').click();
        await expect.poll(() => saveStarted).toBe(true);
      }
      await page.locator('.nav-item[data-view="manage"]').click();
      await page.getByRole('button', { name: 'Describe', exact: true }).click();
      await answerActionDialog(page, { fields: { value: 'Updated description' } });
      await expect(page.locator('.workspace-card')).toContainText('Updated description');
      await page.locator('.nav-item[data-view="library"]').click();
      await expect(page.locator('#memory-editor')).toBeVisible();
      await expect(page.locator('#editor-memory-title')).toHaveValue('Keep my hidden draft');
      await expect(page.locator('#editor-memory-content')).toHaveValue('Editing metadata must preserve this text.');
      if (pendingSave) {
        releaseSave();
        await expect(page.locator('#editor-error')).toContainText('Your draft is retained');
      }
      expect(errors.filter(error => error !==
        'Failed to load resource: the server responded with a status of 503 (Service Unavailable)')).toEqual([]);
    } finally {
      releaseSave();
    }
  });
}

test('Source completion preserves an editor while its save is pending and then fails', async ({ page }) => {
  const errors = browserErrors(page);
  const requests = await mockApi(page);
  let releaseIndex, releaseSave;
  const indexPending = new Promise(resolve => { releaseIndex = resolve; });
  const savePending = new Promise(resolve => { releaseSave = resolve; });
  let indexStarted = false, saveStarted = false;
  await page.route('**/api/code/index', async route => {
    indexStarted = true;
    await indexPending;
    await fulfillJson(route, { files_indexed: 1, symbols: 2 });
  });
  await page.route('**/api/remember', async route => {
    saveStarted = true;
    await savePending;
    await route.fulfill({ status: 503, json: { detail: 'Save unavailable' } });
  });
  try {
    await page.goto('/');
    await page.locator('.nav-item[data-view="library"]').click();
    await page.locator('#import-menu-button').click();
    await page.locator('#import-sources-button').click();
    await page.locator('#code-index-repo').fill('engraphis');
    await page.locator('#code-index-root').fill('/srv/engraphis');
    await page.locator('#code-index-form button[type="submit"]').click();
    await expect.poll(() => indexStarted).toBe(true);
    await page.locator('#sources-close').click();
    await page.locator('#new-memory-button').click();
    await page.locator('#editor-memory-title').fill('Keep the pending draft');
    await page.locator('#editor-memory-content').fill('This draft must survive an import.');
    await page.locator('#memory-editor button[type="submit"]').click();
    await expect.poll(() => saveStarted).toBe(true);
    const libraryLoads = requests.filter(path => path === '/memories').length;
    releaseIndex();
    await expect.poll(() => requests.filter(path => path === '/memories').length).toBeGreaterThan(libraryLoads);
    await expect(page.locator('#memory-editor')).toBeVisible();
    await expect(page.locator('#editor-memory-content')).toHaveValue('This draft must survive an import.');
    releaseSave();
    await expect(page.locator('#editor-error')).toContainText('Your draft is retained');
    await expect(page.locator('#editor-memory-title')).toHaveValue('Keep the pending draft');
    expect(errors.filter(error => error !==
      'Failed to load resource: the server responded with a status of 503 (Service Unavailable)')).toEqual([]);
  } finally {
    releaseIndex();
    releaseSave();
  }
});

test('Fast library reorders are written in gesture order while the first write is pending', async ({ page }) => {
  const errors = browserErrors(page);
  const ordered = [...memories, { ...memories[0], id: 'mem_third', title: 'Third record' }];
  await mockApi(page, { memoriesByWorkspace: { [workspace]: ordered } });
  await page.addInitScript(() => {
    const fetch = window.fetch.bind(window);
    window.__reorderFetches = [];
    window.fetch = (url, options) => {
      if (String(url).includes('/api/memories/reorder')) {
        window.__reorderFetches.push(JSON.parse(options.body).ids);
      }
      return fetch(url, options);
    };
  });
  let releaseFirst;
  const firstPending = new Promise(resolve => { releaseFirst = resolve; });
  const writes = [], committed = [];
  await page.route('**/api/memories/reorder', async route => {
    const ids = route.request().postDataJSON().ids;
    writes.push(ids);
    if (writes.length === 1) await firstPending;
    committed.push(ids);
    await fulfillJson(route, { updated: ids.length });
  });
  try {
    await page.goto('/');
    await page.locator('.nav-item[data-view="library"]').click();
    const cards = page.locator('#library-list [role="option"]');
    await expect(cards).toHaveCount(3);
    await cards.first().focus();
    await page.keyboard.press('Alt+ArrowDown');
    await expect.poll(() => writes.length).toBe(1);
    await page.keyboard.press('Alt+ArrowDown');
    await expect(cards.nth(2)).toContainText('Database choice');
    expect(await page.evaluate(() => window.__reorderFetches.length)).toBe(1);
    releaseFirst();
    await expect.poll(() => committed.length).toBe(2);
    expect(committed).toEqual([
      ['mem_safety', 'mem_database', 'mem_third'],
      ['mem_safety', 'mem_third', 'mem_database'],
    ]);
    await expect(page.locator('#library-reorder-status')).toContainText('position 3');
    expect(errors).toEqual([]);
  } finally {
    releaseFirst();
  }
});

test('Home shows memory health and the selected project’s last-session handoff', async ({ page }) => {
  const errors = browserErrors(page);
  await mockApi(page);
  await page.route('**/api/analytics/health**', route => fulfillJson(route, {
    workspace,
    decay_distribution: [
      { bucket: 'critical', label: '< 20%', count: 1 },
      { bucket: 'strong', label: '> 80%', count: 4 },
    ],
    orphan_count: 2,
    conflict_frequency: { total: 3, last_7d: 1 },
  }));
  await page.route('**/api/repos**', route => fulfillJson(route, { repos: [{ id: 'repo_api', name: 'api' }] }));
  await page.route('**/api/proactive**', route => {
    const scoped = new URL(route.request().url()).searchParams.get('repo') === 'api';
    return fulfillJson(route, scoped
      ? { workspace, memories: [], handoff: {
        summary: 'Shipped the migration.', outcome: 'done', open_threads: ['Rotate the staging keys'],
      } }
      : { workspace, memories, handoff: null });
  });
  await page.goto('/');

  const health = page.locator('#home-health');
  await expect(health).toContainText('Without entity links');
  await expect(health).toContainText('Conflicts · 7 days');
  await expect(health.getByLabel('Retention > 80%: 4 memories')).toBeAttached();
  // Handoffs belong to a project, so none is shown for "All projects".
  await expect(page.locator('#home-handoff')).toBeHidden();
  await page.locator('#project-select').selectOption('api');
  const handoff = page.locator('#home-handoff');
  await expect(handoff).toBeVisible();
  await expect(page.locator('#home-handoff-project')).toHaveText('api');
  await expect(handoff).toContainText('Shipped the migration.');
  await expect(handoff).toContainText('Outcome: done');
  await expect(handoff.getByRole('listitem')).toHaveText(['Rotate the staging keys']);
  expect(errors).toEqual([]);
});

test('Ask shows each candidate’s rank, support and retention', async ({ page }) => {
  const errors = browserErrors(page);
  await mockApi(page, {
    rawCandidates: [
      { ...memories[0], relative_score: 0.9, absolute_support: 0.62, retention: 0.8, arm: 'lexical' },
      { ...memories[1], relative_score: 0.45, absolute_support: 0.1, retention: 0.25, arm: 'vector' },
    ],
  });
  await page.goto('/');
  await page.locator('.nav-item[data-view="ask"]').click();
  await page.locator('#ask-input').fill('Which database?');
  await page.getByRole('button', { name: 'Grounded answer', exact: true }).click();
  await expect(page.locator('#answer-panel')).toContainText('Postgres 16');
  await page.locator('.retrieval-details summary').click();
  const scores = page.locator('#retrieval-list .retrieval-scores');
  await expect(scores).toHaveCount(2);
  await expect(scores.first()).toContainText('Rank #1');
  await expect(scores.first()).toContainText('0.90');
  await expect(scores.first()).toContainText('0.62');
  await expect(scores.first()).toContainText('80%');
  await expect(scores.nth(1)).toContainText('25%');
  await expect(page.locator('#retrieval-list')).toContainText('Found by lexical retrieval');
  expect(errors).toEqual([]);
});

test('A missing embedding model is explained and rechecked without resetting open work', async ({ page }) => {
  const errors = browserErrors(page);
  const requests = await mockApi(page);
  let embedder = { semantic: false, model: 'all-MiniLM-L6-v2' };
  await page.route('**/api/bootstrap*', route => fulfillJson(route, {
    license: license(),
    workspaces: [{ name: workspace, memories: memories.length }],
    stats: { memories: memories.length, total_rows: memories.length, workspaces: 1, sessions: 1 },
    embedder,
  }));
  await page.goto('/');
  const banner = page.locator('#embedder-banner');
  await expect(banner).toBeVisible();
  await expect(banner).toContainText('The configured model all-MiniLM-L6-v2 is not loaded');

  await page.locator('.nav-item[data-view="library"]').click();
  await page.locator('#library-list [role="option"]').first().press('Enter');
  await expect(page.locator('#memory-detail')).toContainText('Postgres 16');
  const libraryLoads = requests.filter(path => path === '/memories').length;
  embedder = { semantic: true, model: 'all-MiniLM-L6-v2' };
  await page.locator('#embedder-recheck').click();
  await expect(banner).toBeHidden();
  await expect(page.locator('#notice-banner')).toContainText('Semantic search is on.');
  // The open memory survives: a recheck never reselects the workspace.
  await expect(page.locator('#memory-detail')).toContainText('Postgres 16');
  expect(requests.filter(path => path === '/memories').length).toBe(libraryLoads);
  expect(errors).toEqual([]);
});

test('Timeline shows validity windows and narrows to superseded versions', async ({ page }) => {
  const errors = browserErrors(page);
  await mockApi(page);
  const history = Array.from({ length: 60 }, (_, index) => (
    { ...memories[0], id: `mem_live_${index}`, valid_from: 1_700_000_000, provenance: { source: 'human:ledger' } }
  )).concat([
    {
      id: 'mem_database_old', title: 'Database choice', content: 'MySQL 8 was the main database.',
      memory_type: 'semantic', valid_from: -1, valid_to: 0, ingested_at: 1,
    },
  ]);
  const now = Math.floor(Date.now() / 1000);
  history.unshift(
    { ...memories[0], id: 'mem_scheduled', valid_from: 0, valid_to: now + 86400, provenance: { source: 'human:ledger' } },
    { ...memories[0], id: 'mem_planned', valid_from: now + 86400 },
  );
  const queries = [];
  await page.route('**/api/timeline**', route => {
    const params = new URL(route.request().url()).searchParams;
    const closed = params.get('closed_only') === 'true';
    queries.push(closed);
    const eligible = closed ? history.filter(item => item.valid_to != null && item.valid_to <= now) : history;
    return fulfillJson(route, { history: eligible.slice(0, Number(params.get('limit'))) });
  });
  await page.goto('/');
  await page.locator('.nav-item[data-view="provenance"]').click();
  await page.getByRole('tab', { name: 'Timeline' }).click();
  await page.locator('#timeline-input').fill('database');
  await page.locator('#timeline-form button[type="submit"]').click();

  const cards = page.locator('#timeline-result .temporal-card');
  await expect(cards).toHaveCount(50);
  await expect(cards.first().locator('.temporal-state')).toHaveText('current');
  await expect(cards.nth(1).locator('.temporal-state')).toHaveText('future');
  await expect(cards.first()).toContainText('human:ledger');
  const epoch = await page.evaluate(() => new Intl.DateTimeFormat(undefined,
    { dateStyle: 'medium', timeStyle: 'short' }).format(new Date(0)));
  await expect(cards.first().locator('.temporal-meta')).toContainText(epoch);
  await page.locator('#timeline-closed-only').check();
  await expect(cards).toHaveCount(1);
  await expect(cards.first()).toContainText('MySQL 8');
  await expect(cards.first().locator('.temporal-state')).toHaveText('past');
  await expect(cards.first().locator('.temporal-meta')).not.toContainText('— now');
  await expect(cards.first().locator('.temporal-meta')).toContainText(epoch);
  expect(queries).toEqual([false, true]);
  expect(errors).toEqual([]);
});

test('Sources index a repository and send a database connection string only once', async ({ page }) => {
  const errors = browserErrors(page);
  await mockApi(page);
  const posted = [];
  let releasePostgres = null;
  await page.route('**/api/code/index', route => {
    posted.push(['code', JSON.parse(route.request().postData() || '{}')]);
    return fulfillJson(route, { files_indexed: 3, files_unchanged: 1, symbols: 12, edges: 4, code_memory_links: 2 });
  });
  await page.route('**/api/resources/postgres', async route => {
    posted.push(['postgres', JSON.parse(route.request().postData() || '{}')]);
    await new Promise(resolve => { releasePostgres = resolve; });
    return fulfillJson(route, { schema: { tables: 2 }, entities: 5, relations: 1 });
  });
  await page.goto('/');
  await page.locator('.nav-item[data-view="library"]').click();
  await page.locator('#import-menu-button').click();
  await page.locator('#import-sources-button').click();
  const dialog = page.locator('#sources-dialog');
  await expect(dialog).toBeVisible();
  await expect(page.locator('#code-index-repo')).toBeFocused();

  await page.locator('#code-index-repo').fill('engraphis');
  await page.locator('#code-index-root').fill('/srv/engraphis');
  await page.locator('#code-index-form button[type="submit"]').click();
  await expect(page.locator('#code-index-status')).toContainText(
    'engraphis: 3 changed and 1 unchanged files · 12 symbols · 4 edges · 2 memory links.',
  );

  await page.locator('#postgres-dsn').fill('postgresql://reader:s3cret@db.internal/app');
  await page.locator('#postgres-repo').fill('app-db');
  await page.locator('#postgres-import-form button[type="submit"]').click();
  // The secret leaves the page before the import has even answered.
  await expect.poll(() => posted.length).toBe(2);
  await expect(page.locator('#postgres-dsn')).toHaveValue('');
  releasePostgres();
  await expect(page.locator('#postgres-import-status')).toContainText(
    'Imported 2 tables, 5 entities and 1 relation. The connection string was not stored.',
  );
  expect(posted).toEqual([
    ['code', { workspace, repo: 'engraphis', root_path: '/srv/engraphis' }],
    ['postgres', { workspace, repo: 'app-db', dsn: 'postgresql://reader:s3cret@db.internal/app' }],
  ]);
  await page.locator('#sources-close').click();
  await expect(dialog).toBeHidden();
  await expect(page.locator('#import-menu-button')).toBeFocused();
  expect(errors).toEqual([]);
});

test('Action dialogs cannot be reordered by bidi controls hidden in untrusted names', async ({ page }) => {
  const errors = browserErrors(page);
  await mockApi(page);
  await page.goto('/');
  // U+202E reverses the text after it; U+2066..U+2069 isolate. A memory title or workspace
  // name carrying them could make one action read as another inside the confirmation.
  const answer = page.evaluate(() => window.EngraphisDialog.confirm({
    title: 'Retire ‮tpmorp rof evorppA',
    message: ['Retire ⁦“notes”⁩ now?', 'Name: ‭abc‬'],
    confirmLabel: 'Retire',
    danger: true,
  }));
  const dialog = page.locator('#action-dialog');
  await expect(dialog).toBeVisible();
  const shown = await dialog.evaluate(element => element.textContent);
  expect(shown).not.toMatch(/[‪-‮⁦-⁩]/);
  await expect(page.locator('#action-dialog-title')).toHaveText('Retire tpmorp rof evorppA');
  // A destructive confirmation starts on Cancel, and cancelling resolves false.
  await expect(page.locator('#action-dialog-cancel')).toBeFocused();
  await page.keyboard.press('Escape');
  expect(await answer).toBe(false);
  expect(errors).toEqual([]);
});

async function openQuickImport(page) {
  await page.goto('/');
  await page.locator('.nav-item[data-view="library"]').click();
  await page.locator('#import-menu-button').click();
  await page.locator('#import-quick-button').click();
  await expect(page.locator('#quick-import-dialog')).toBeVisible();
}

test('review regression: Quick import shows bounded per-file failures as inert text', async ({ page }) => {
  const errors = browserErrors(page);
  await mockApi(page);
  const unsafeName = '<img src=x onerror="window.__importErrorXss=true">.pdf';
  const details = Array.from({ length: 52 }, (_, index) => ({
    file: index === 0 ? unsafeName : `unreadable-${index}.pdf`,
    error: index === 0 ? 'PDF is encrypted; unlock it and retry.' : 'upload content could not be processed',
  }));
  await page.route('**/api/workspaces/import-files', route => fulfillJson(route, {
    imported: 1, skipped: 0, errors: details.length, details,
    warnings: [{ file: 'notes.md', warnings: ['Some formatting was omitted.'] }],
  }));
  await openQuickImport(page);
  await page.locator('#quick-import-files').setInputFiles({
    name: 'notes.md', mimeType: 'text/markdown', buffer: Buffer.from('Synthetic import notes.'),
  });
  const status = page.locator('#quick-import-status');
  await expect(status).toContainText('1 file imported · 0 skipped · 52 errors');
  const failures = status.locator('details').filter({ hasText: '52 files with errors' });
  await expect(failures).toBeVisible();
  await failures.locator('summary').click();
  await expect(failures.locator('li')).toHaveCount(51);
  await expect(failures.locator('li').first()).toHaveText(`${unsafeName} — PDF is encrypted; unlock it and retry.`);
  await expect(failures.locator('li').last()).toHaveText('2 more not shown.');
  await expect(status.locator('img')).toHaveCount(0);
  expect(await page.evaluate(() => window.__importErrorXss)).toBeUndefined();
  const warnings = status.locator('details').filter({ hasText: '1 file with warnings' });
  await warnings.locator('summary').click();
  await expect(warnings).toContainText('notes.md — Some formatting was omitted.');
  await expect(page.locator('#quick-import-choose-files')).toBeEnabled();
  expect(errors).toEqual([]);
});

test('review regression: Timeline keeps world validity separate from system expiry', async ({ page }) => {
  const errors = browserErrors(page);
  await mockApi(page);
  const now = Math.floor(Date.now() / 1000);
  const history = [
    { ...memories[0], id: 'scheduled-retention', valid_from: 0, expired_at: now + 86400 },
    { ...memories[0], id: 'retired-system-version', valid_from: 0, expired_at: now - 60 },
    { ...memories[0], id: 'closed-world-interval', valid_from: -1, valid_to: 0, expired_at: now + 86400 },
  ];
  await page.route('**/api/timeline**', route => fulfillJson(route, { history }));
  await page.goto('/');
  await page.locator('.nav-item[data-view="provenance"]').click();
  await page.getByRole('tab', { name: 'Timeline' }).click();
  await page.locator('#timeline-input').fill('database');
  await page.locator('#timeline-form button[type="submit"]').click();
  const cards = page.locator('#timeline-result .temporal-card');
  await expect(cards).toHaveCount(3);
  const validity = card => card.locator('.temporal-meta > div').filter({ hasText: 'Valid time' }).locator('dd');
  await expect(validity(cards.nth(0))).toHaveText(/ — now$/);
  await expect(validity(cards.nth(1))).toHaveText(/ — now$/);
  await expect(cards.nth(0).locator('.temporal-state')).toHaveText('current');
  await expect(cards.nth(1).locator('.temporal-state')).toHaveText('past');
  await expect(validity(cards.nth(2))).not.toHaveText(/ — now$/);
  const epoch = await page.evaluate(() => new Intl.DateTimeFormat(undefined,
    { dateStyle: 'medium', timeStyle: 'short' }).format(new Date(0)));
  await expect(validity(cards.nth(2))).toHaveText(new RegExp(` — ${epoch.replace(/[.*+?^${}()|[\]\\]/g, '\\$&')}$`));
  expect(errors).toEqual([]);
});

test('review regression: Every node applies and persists custom entity colours', async ({ page }) => {
  const errors = browserErrors(page);
  const everyAssets = [];
  page.on('request', request => {
    if (new URL(request.url()).pathname.endsWith('/v2-assets/engraphis-graph-every.js')) everyAssets.push(request.url());
  });
  await mockApi(page);
  await page.goto('/');
  await page.locator('.nav-item[data-view="relations"]').click();
  await revealAdvancedGraphControls(page);
  await page.locator('[data-graph-preset-choice="every"]').click();
  await expect(page.locator('#graph-mode')).toContainText('All nodes');
  await expect(page.locator('#graph-canvas')).toHaveAttribute('aria-busy', 'false');
  await page.locator('[data-graph-color-choice="type"]').click();
  await page.getByLabel('Colour for Person or concept nodes').fill('#ff8800');
  await expect(page.locator('[data-graph-palette-choice="custom"]')).toHaveAttribute('aria-pressed', 'true');
  await expect(page.locator('#graph-legend-list li').first().locator('svg circle')).toHaveAttribute('fill', '#ff8800');
  await expect.poll(() => page.evaluate(() => {
    const preferences = JSON.parse(localStorage.getItem('engraphis-ledger-graph-preferences-v1') || '{}');
    return Object.values(preferences.typeColors || {});
  })).toContain('#ff8800');
  expect(everyAssets).toHaveLength(1);
  expect(errors).toEqual([]);

  await page.reload();
  await page.locator('.nav-item[data-view="relations"]').click();
  await revealAdvancedGraphControls(page);
  await expect(page.getByLabel('Colour for Person or concept nodes')).toHaveValue('#ff8800');
  await page.locator('[data-graph-preset-choice="every"]').click();
  await expect(page.locator('#graph-mode')).toContainText('All nodes');
  await expect(page.locator('#graph-canvas')).toHaveAttribute('aria-busy', 'false');
  await expect(page.getByLabel('Colour for Person or concept nodes')).toHaveValue('#ff8800');
  await expect(page.locator('#graph-legend-list li').first().locator('svg circle')).toHaveAttribute('fill', '#ff8800');
  expect(errors).toEqual([]);
});

async function makeImportFolder(testInfo, withReadableFile) {
  const path = require('node:path');
  const root = testInfo.outputPath('folder-fixture');
  const deep = path.join(root, ...Array.from({ length: 6 }, (_, index) => `ordinary-project-${index}-${'a'.repeat(23)}`));
  await fs.mkdir(deep, { recursive: true });
  await fs.writeFile(path.join(deep, 'deep-notes.md'), 'Synthetic deeply nested notes.');
  if (withReadableFile) {
    await fs.writeFile(path.join(root, 'readable.md'), 'Synthetic readable notes.');
    // Python bounds Unicode code points, not UTF-16 units. This valid relative
    // name exceeds 200 UTF-16 units and must still reach the import API.
    const unicode = path.join(root, ...Array.from({ length: 5 }, () => '🌍'.repeat(22)));
    await fs.mkdir(unicode, { recursive: true });
    await fs.writeFile(path.join(unicode, 'world-notes.md'), 'Synthetic Unicode path notes.');
  }
  // Native Chromium directory enumeration needs the Windows extended-length path.
  return process.platform === 'win32' ? path.toNamespacedPath(root) : root;
}

for (const withReadableFile of [true, false]) {
  test(`review regression: Quick import reports long folder paths ${withReadableFile ? 'without aborting valid files' : 'when every file is skipped'}`, async ({ page }, testInfo) => {
    const errors = browserErrors(page);
    await mockApi(page);
    const uploaded = [];
    await page.route('**/api/workspaces/import-files', route => {
      const filenames = [...(route.request().postData() || '').matchAll(/name="files"; filename="([^"]*)"/g)].map(match => match[1]);
      uploaded.push(filenames);
      if (filenames.some(name => Array.from(name.trim()).length > 200)) {
        return route.fulfill({ status: 400, json: { detail: 'name exceeds 200 characters' } });
      }
      return fulfillJson(route, { imported: filenames.length, skipped: 0, errors: 0 });
    });
    await openQuickImport(page);
    const folder = await makeImportFolder(testInfo, withReadableFile);
    await page.locator('#quick-import-folder').setInputFiles(folder);
    const status = page.locator('#quick-import-status');
    await expect(status).toContainText(`${withReadableFile ? '2 files' : '0 files'} imported · 1 skipped · 0 errors`);
    const warnings = status.locator('details').filter({ hasText: '1 file with warnings' });
    await warnings.locator('summary').click();
    await expect(warnings).toContainText('deep-notes.md');
    await expect(warnings).toContainText('200-character');
    await expect(page.locator('#quick-import-choose-folder')).toBeEnabled();
    await expect(page.locator('#quick-import-form')).toHaveAttribute('aria-busy', 'false');
    if (withReadableFile) {
      expect(uploaded).toHaveLength(1);
      expect(uploaded[0]).toHaveLength(2);
      expect(uploaded[0].some(name => name.endsWith('/readable.md'))).toBe(true);
      const unicode = uploaded[0].find(name => name.endsWith('/world-notes.md'));
      expect(unicode.length).toBeGreaterThan(200);
      expect(Array.from(unicode).length).toBeLessThanOrEqual(200);
    } else {
      expect(uploaded).toEqual([]);
    }
    expect(errors).toEqual([]);
  });
}


test('Automation editor preserves zero idle and enforces the actual API numeric bounds', async ({ page }) => {
  const requests = await mockApi(page, {
    automationPolicy: { enabled: false, cadence_hours: 1, dream: false,
      dream_min_new: 2, dream_idle_minutes: 0, infer: false, version: 1 },
  });
  await page.goto('/');
  await page.getByRole('button', { name: 'Settings' }).click();
  await page.getByRole('tab', { name: 'Automation' }).click();
  const fields = [
    ['#automation-cadence', '1', '720', '1'],
    ['#automation-dream-min', '2', '10000', '2'],
    ['#automation-dream-idle', '0', '10080', '0'],
  ];
  for (const [selector, minimum, maximum, value] of fields) {
    const field = page.locator(selector);
    await expect(field).toHaveAttribute('min', minimum);
    await expect(field).toHaveAttribute('max', maximum);
    await expect(field).toHaveAttribute('required', '');
    await expect(field).toHaveValue(value);
    for (const invalid of [String(Number(minimum) - 1), String(Number(maximum) + 1), '', '2.5']) {
      await field.fill(invalid);
      expect(await field.evaluate(input => input.checkValidity())).toBe(false);
    }
    await field.fill(maximum);
    expect(await field.evaluate(input => input.checkValidity())).toBe(true);
  }
  await page.locator('#automation-dream-idle').fill('0');
  await page.getByRole('button', { name: 'Save hosted policy', exact: true }).click();
  await expect.poll(() => requests.automationPolicies.length).toBe(1);
  expect(requests.automationPolicies[0]).toMatchObject({ cadence_hours: 720,
    dream_min_new: 10000, dream_idle_minutes: 0, dream_enabled: false, infer: false });
  await page.reload();
  await page.getByRole('button', { name: 'Settings' }).click();
  await page.getByRole('tab', { name: 'Automation' }).click();
  await expect(page.locator('#automation-dream-idle')).toHaveValue('0');
});

test('Automation editor uses service defaults for missing or null numeric values', async ({ page }) => {
  await mockApi(page, { automationPolicy: { enabled: false, cadence_hours: null,
    dream_enabled: null, dream_min_new: null, dream_idle_minutes: null, infer: null, version: 1 } });
  await page.goto('/');
  await page.getByRole('button', { name: 'Settings' }).click();
  await page.getByRole('tab', { name: 'Automation' }).click();
  await expect(page.locator('#automation-cadence')).toHaveValue('24');
  await expect(page.locator('#automation-dream-min')).toHaveValue('25');
  await expect(page.locator('#automation-dream-idle')).toHaveValue('15');
  await expect(page.locator('#automation-dream')).toBeChecked();
});


for (const cadenceMinutes of [15, 90]) {
  test(`Automation cadence ${cadenceMinutes} minutes survives unrelated saves and explicit one-hour edits`, async ({ page }) => {
    const errors = browserErrors(page);
    const requests = await mockApi(page, {
      automationPolicy: { enabled: false, cadence_minutes: cadenceMinutes, cadence_hours: 1,
        dream: false, dream_min_new: 2, dream_idle_minutes: 0, infer: false, version: 1 },
    });
    await page.goto('/');
    await page.getByRole('button', { name: 'Settings' }).click();
    await page.getByRole('tab', { name: 'Automation' }).click();
    const result = page.locator('#automation-result');
    const hours = page.locator('#automation-cadence');
    await expect(hours).toHaveValue('1');
    await page.locator('#automation-dream-min').fill('3');
    await page.getByRole('button', { name: 'Save hosted policy', exact: true }).click();
    await expect.poll(() => requests.automationPolicies.length).toBe(1);
    expect(requests.automationPolicies[0]).not.toHaveProperty('cadence_hours');
    expect(requests.automationPolicies[0]).toMatchObject({ dream_min_new: 3, dream_idle_minutes: 0 });
    await expect(result).toContainText(`Current cadence: every ${cadenceMinutes} minutes.`);

    await page.reload();
    await page.getByRole('button', { name: 'Settings' }).click();
    await page.getByRole('tab', { name: 'Automation' }).click();
    await expect(result).toContainText(`Current cadence: every ${cadenceMinutes} minutes.`);
    await expect(hours).toHaveValue('1');
    // Real input intent matters even though the initial display is already 1.
    await hours.fill('1');
    await page.getByRole('button', { name: 'Save hosted policy', exact: true }).click();
    await expect.poll(() => requests.automationPolicies.length).toBe(2);
    expect(requests.automationPolicies[1]).toMatchObject({ cadence_hours: 1, dream_min_new: 3 });
    await expect(result).toContainText('Current cadence: every 60 minutes.');
    expect(errors).toEqual([]);
  });
}


test('replacing the cloud account clears old personal allowances before loading the new totals', async ({ page }) => {
  const active = { ...license(), plan: 'pro', access_state: 'active', cloud_access_active: true };
  await mockApi(page, { license: active });
  let expired = false;
  let switched = false;
  await page.route('**/api/license*', route => route.fulfill({
    json: expired && !switched ? { ...active, access_state: 'inactive', cloud_access_active: false } : active,
  }));
  let release;
  const pending = new Promise(resolve => { release = resolve; });
  await page.route('**/api/cloud/connect', async route => {
    switched = true;
    await route.fulfill({ json: { license: active } });
  });
  await page.route('**/api/v2/cloud/allowances*', async route => {
    const remaining = switched ? 37 : 81;
    if (expired) await pending;
    await route.fulfill({ json: {
      connected: true, plan: 'pro', access_state: 'active', checked_at: 1,
      llm: { available: true, status: 'active', remaining, limit: 100 },
      jev: { available: true, status: 'active', remaining, limit: 250 },
    } });
  });

  await page.goto('/');
  await page.getByRole('button', { name: 'Settings' }).click();
  await page.getByRole('tab', { name: 'Plans & billing' }).click();
  const card = page.locator('#cloud-allowances-card');
  await expect(card).toContainText('81 / 100');
  // Access lapses while the old quota is still displayed. Reopening Plans
  // enables account replacement and starts a quota read that has yet to return.
  expired = true;
  await page.getByRole('tab', { name: 'Workspaces', exact: true }).click();
  await page.getByRole('tab', { name: 'Plans & billing' }).click();
  await page.getByRole('button', { name: 'Connect with token', exact: true }).first().click();
  try {
    await answerActionDialog(page, { fields: { token: 'engr_ct_offline_browser_fixture' } });
    await expect(card).not.toContainText('81 / 100');
  } finally {
    release();
  }
  await expect(card).toContainText('37 / 100');
});
