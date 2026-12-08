import test from 'node:test';
import assert from 'node:assert/strict';

import {
  AUTO_JUMP_STORAGE_KEY,
  buildTaskReturnTarget,
  computeTaskHeaderCounts,
  detectTaskNotifications,
  filterSuppressedTaskAlerts,
  isFengshenExportAuthActive,
  readAutoJumpPreference,
  writeAutoJumpPreference,
  type StorageLike,
  type TaskStatusAlert,
} from '../src/lib/taskWorkflow';

function createMemoryStorage(initial: Record<string, string> = {}): StorageLike {
  const store = new Map<string, string>(Object.entries(initial));
  return {
    getItem(key) {
      return store.has(key) ? store.get(key)! : null;
    },
    setItem(key, value) {
      store.set(key, value);
    },
  };
}

test('auto-jump preference defaults to true and persists toggle changes', () => {
  const storage = createMemoryStorage();
  assert.equal(readAutoJumpPreference(storage), true);

  writeAutoJumpPreference(false, storage);
  assert.equal(storage.getItem(AUTO_JUMP_STORAGE_KEY), '0');
  assert.equal(readAutoJumpPreference(storage), false);

  writeAutoJumpPreference(true, storage);
  assert.equal(storage.getItem(AUTO_JUMP_STORAGE_KEY), '1');
  assert.equal(readAutoJumpPreference(storage), true);
});

test('buildTaskReturnTarget maps collection, report, payroll, and approval views cleanly', () => {
  const fromFengshen = buildTaskReturnTarget({
    workspaceView: 'create',
    taskKind: 'download',
    downloadPlatform: 'fengshen',
    payrollSubView: 'batches',
  });
  assert.deepEqual(fromFengshen, {
    label: '返回风神数据',
    action: { type: 'platform', platform: 'fengshen' },
  });

  const fromProblemReport = buildTaskReturnTarget({
    workspaceView: 'create',
    taskKind: 'generate',
    downloadPlatform: 'fengshen',
    payrollSubView: 'batches',
    reportId: 'problem',
  });
  assert.deepEqual(fromProblemReport, {
    label: '返回问题单',
    action: { type: 'report', reportId: 'problem' },
  });

  const fromPayroll = buildTaskReturnTarget({
    workspaceView: 'create',
    taskKind: 'payroll',
    downloadPlatform: 'fengshen',
    payrollSubView: 'batches',
  });
  assert.deepEqual(fromPayroll, {
    label: '返回兼职核算',
    action: { type: 'payroll', subView: 'batches' },
  });

  const fromHistory = buildTaskReturnTarget({
    workspaceView: 'history',
    taskKind: 'download',
    downloadPlatform: 'fengshen',
    payrollSubView: 'batches',
  });
  assert.equal(fromHistory, null);
});

test('detectTaskNotifications suppresses initial hydration and emits completed / blocked alerts once per transition', () => {
  const seen = new Set<string>();
  const initialRecords = [
    { id: 't1', status: 'running', title: '配送费、违规扣款', datasets: ['delivery_waybill'], available_files: 0 },
    { id: 't2', status: 'running', title: '新蓝橙骑手档案', datasets: ['lcmdr_archive'], available_files: 0 },
    { id: 't3', status: 'running', title: '问题单', kind: 'generate', datasets: ['problem'], available_files: 0 },
    { id: 't4', status: 'success', title: '旧已完成任务', datasets: ['rider_info'], available_files: 2 },
  ];

  // Initial hydration must not fire notifications
  const first = detectTaskNotifications(null, initialRecords, seen, { now: 1000 });
  assert.equal(first.alerts.length, 0);
  assert.equal(first.nextSnapshot.get('t1'), 'running');

  // Second poll: t1 succeeds, t2 waits for login, t3 fails partially, t4 stays success
  const second = detectTaskNotifications(
    first.nextSnapshot,
    [
      { id: 't1', status: 'success', title: '配送费、违规扣款', datasets: ['delivery_waybill'], available_files: 3 },
      { id: 't2', status: 'waiting_login', title: '新蓝橙骑手档案', datasets: ['lcmdr_archive'], available_files: 0 },
      { id: 't3', status: 'partial', title: '问题单', kind: 'generate', datasets: ['problem'], available_files: 1, failed_items: 2 },
      { id: 't4', status: 'success', title: '旧已完成任务', datasets: ['rider_info'], available_files: 2 },
    ],
    seen,
    { now: 2000 },
  );

  assert.equal(second.alerts.length, 3);
  const byTask = new Map(second.alerts.map(a => [a.taskId, a]));

  assert.equal(byTask.get('t1')?.kind, 'completed');
  assert.equal(byTask.get('t1')?.canOpenDir, true);
  assert.equal(byTask.get('t1')?.needsAuth, false);

  assert.equal(byTask.get('t2')?.kind, 'blocked');
  assert.equal(byTask.get('t2')?.needsAuth, true);
  assert.equal(byTask.get('t2')?.primarySystem, 'lanorange_mdr');

  assert.equal(byTask.get('t3')?.kind, 'blocked');
  assert.equal(byTask.get('t3')?.canOpenDir, true);
  assert.match(byTask.get('t3')?.subtitle || '', /2 项/);

  // Deduplication prevents re-firing the same transition
  for (const alert of second.alerts) seen.add(alert.key);
  const third = detectTaskNotifications(
    first.nextSnapshot,
    [
      { id: 't1', status: 'success', title: '配送费、违规扣款', datasets: ['delivery_waybill'], available_files: 3 },
    ],
    seen,
    { now: 3000 },
  );
  assert.equal(third.alerts.length, 0);

  // Fast-failing or fast-completing tasks created after hydration still notify even if never polled as running
  const fast = detectTaskNotifications(
    third.nextSnapshot,
    [
      {
        id: 't5',
        status: 'error',
        title: '异常骑手跟进',
        datasets: ['abnormal_followup'],
        error: '缺少依赖字段',
        created_at: new Date(3500).toISOString(),
      },
      {
        id: 't6',
        status: 'success',
        title: '新蓝橙档案',
        datasets: ['lcmdr_archive'],
        available_files: 1,
        created_at: new Date(3600).toISOString(),
      },
    ],
    seen,
    { now: 4000, hydratedAt: 3000 },
  );
  assert.equal(fast.alerts.length, 2);
  assert.equal(fast.alerts.find(a => a.taskId === 't5')?.kind, 'blocked');
  assert.equal(fast.alerts.find(a => a.taskId === 't6')?.kind, 'completed');
});

test('computeTaskHeaderCounts separates running, attention, and ready counts cleanly', () => {
  const counts = computeTaskHeaderCounts([
    { status: 'running' },
    { status: 'queued' },
    { status: 'waiting_login' },
    { status: 'partial' },
    { status: 'error' },
    { status: 'success' },
    { status: 'success' },
    { status: 'cancelled' },
  ]);
  assert.deepEqual(counts, {
    activeCount: 2,
    attentionCount: 3,
    readyCount: 2,
  });
});

test('isFengshenExportAuthActive only matches active export challenges', () => {
  assert.equal(isFengshenExportAuthActive(null), false);
  assert.equal(isFengshenExportAuthActive({ purpose: 'export', challenge_id: 'c1', state: 'waiting_login' }), true);
  assert.equal(isFengshenExportAuthActive({ purpose: 'export', challenge_id: 'c1', state: 'ready' }), false);
  assert.equal(isFengshenExportAuthActive({ purpose: 'export', challenge_id: '', state: 'waiting_login' }), false);
  assert.equal(isFengshenExportAuthActive({ purpose: 'login', challenge_id: 'c1', state: 'waiting_login' }), false);
});

test('filterSuppressedTaskAlerts suppresses duplicate fengshen waiting_login cards during export SMS auth', () => {
  const payrollFengshenWait: TaskStatusAlert = {
    key: 'payroll:waitlogin:batch1:platform',
    taskId: '',
    kind: 'blocked',
    status: 'waiting_login',
    title: '三亚 · 等待平台登录',
    subtitle: '资料准备已暂停，完成认证后自动继续',
    primarySystem: 'fengshen',
    canOpenDir: false,
    needsAuth: true,
    createdAt: 1000,
    payrollBatchId: 'batch1',
  };
  const inlineExportSms: TaskStatusAlert = {
    key: 'auth:fengshen:export:c1',
    taskId: '',
    kind: 'blocked',
    status: 'waiting_login',
    title: '风神导出安全验证',
    subtitle: '请输入 6 位验证码',
    primarySystem: 'fengshen',
    canOpenDir: false,
    needsAuth: false,
    createdAt: 2000,
    inlineAuth: {
      challengeId: 'c1',
      stage: 'sms_sent',
      purpose: 'export',
    },
  };
  const baizeWait: TaskStatusAlert = {
    key: 'payroll:waitlogin:batch2:白泽',
    taskId: '',
    kind: 'blocked',
    status: 'waiting_login',
    title: '三亚 · 等待白泽登录',
    subtitle: '资料准备已暂停，完成认证后自动继续',
    primarySystem: 'baize',
    canOpenDir: false,
    needsAuth: true,
    createdAt: 1500,
    payrollBatchId: 'batch2',
  };
  const completedAlert: TaskStatusAlert = {
    key: 'payroll:batch3:completed',
    taskId: '',
    kind: 'completed',
    status: 'completed',
    title: '海口 · 兼职核算完成',
    subtitle: '核算完成，可下载结果',
    primarySystem: 'payroll',
    canOpenDir: false,
    needsAuth: false,
    createdAt: 1800,
    payrollBatchId: 'batch3',
  };

  const allAlerts = [payrollFengshenWait, inlineExportSms, baizeWait, completedAlert];

  // When export SMS auth is active: remove duplicate fengshen waiting_login, keep inline SMS + other platforms + completed
  const activeFiltered = filterSuppressedTaskAlerts(allAlerts, true);
  assert.deepEqual(
    activeFiltered.map(item => item.key),
    ['auth:fengshen:export:c1', 'payroll:waitlogin:batch2:白泽', 'payroll:batch3:completed'],
  );

  // Even after user dismisses the inline SMS card while challenge is still active, duplicate fengshen waiting_login stays suppressed
  const afterDismissFiltered = filterSuppressedTaskAlerts([payrollFengshenWait, baizeWait], true);
  assert.deepEqual(
    afterDismissFiltered.map(item => item.key),
    ['payroll:waitlogin:batch2:白泽'],
  );

  // When export SMS auth is NOT active: keep fengshen waiting_login card
  const inactiveFiltered = filterSuppressedTaskAlerts([payrollFengshenWait, baizeWait], false);
  assert.deepEqual(
    inactiveFiltered.map(item => item.key),
    ['payroll:waitlogin:batch1:platform', 'payroll:waitlogin:batch2:白泽'],
  );
});
