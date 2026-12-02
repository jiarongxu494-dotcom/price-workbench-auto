// Browser-scoped login actions do not use the desktop mouse or keyboard.
export async function ensureErpLogin(context, entryPage, erpUrl, {
  timeout = 180000, log = console.log, poll = 800,
} = {}) {
  const deadline = Date.now() + timeout;
  const clicks = new WeakMap();
  let lastStatus = '';
  const visibleText = (frame, pattern) => frame.getByText(pattern, {exact:typeof pattern==='string'})
    .filter({ visible: true }).first();
  while (Date.now() < deadline) {
    for (const page of context.pages()) {
      if (page.isClosed()) continue;
      let isErp = false;
      try { isErp = new URL(page.url()).origin === new URL(erpUrl).origin; } catch {}
      if (isErp && await visibleText(page, '报表').isVisible().catch(() => false)) {
        log('ERP 已登录。');
        return page;
      }
    }
    for (const page of context.pages()) {
      if (page.isClosed()) continue;
      for (const frame of page.frames()) {
        // The quick-account button is often inside the DingTalk OAuth iframe.
        const actions = [
          ['使用已登录账号', /使用已登录(?:的)?(?:账号|帐号)(?:登录)?|use (?:an? )?(?:already )?(?:logged.in|signed.in) account/i],
          ['立即登录', /^\s*(?:立即登录|log in(?: now)?|sign in(?: now)?)\s*$/i],
          ['钉钉登录', /^\s*(?:钉钉(?:扫码)?登录|(?:sign|log) in with dingtalk)\s*$/i],
        ];
        for (const [label, pattern] of actions) {
          const locator = visibleText(frame, pattern);
          if (!await locator.isVisible().catch(() => false)) continue;
          const history = clicks.get(frame) ?? new Map();
          if (Date.now() - (history.get(label) ?? 0) < 6000) continue;
          history.set(label, Date.now());
          clicks.set(frame, history);
          await locator.click({ timeout: 5000 }).then(() => {
            log(`已点击“${label}”，等待进入中台。`);
          }).catch(error => {
            if (!/detached|closed|navigation/i.test(error.message)) {
              log(`“${label}”暂未响应，将自动重试。`);
            }
          });
        }
      }
    }
    const status = context.pages().filter(p => !p.isClosed()).map(p => {
      try { return new URL(p.url()).hostname; } catch { return ''; }
    }).filter(Boolean).join(' / ');
    if (status !== lastStatus) {
      log('正在等待登录：' + status);
      lastStatus = status;
    }
    await new Promise(resolve => setTimeout(resolve, poll));
  }
  throw new Error('ERP 登录等待超时。已尝试“钉钉登录→使用已登录账号”；如需扫码，请在脚本打开的 Edge 窗口登录后重试。');
}
