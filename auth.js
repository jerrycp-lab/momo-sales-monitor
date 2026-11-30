/* auth.js v1 — 三個頁面共用的登入驗證（即時監控／交叉分析／特賣追蹤）
 * 用法：放在 <head> 最前面 <script src="auth.js"></script>
 * 特賣追蹤（watch.html）是登入頁，先設定 window.MOMO_AUTH_PAGE = true 再載入本檔。
 * 注意：這是網頁層的登入門檻，資料 CSV 仍在公開 repo。
 */
(function () {
  // ★ Apps Script「網頁應用程式」網址（結尾 /exec）；三頁共用，只改這裡
  var API_URL = 'https://script.google.com/macros/s/AKfycbw0V8mwg1QIKXZfdJjQANRgMBsKmrczPapORDEG5s5vOIFbSI8CjXLxPqhtWP6co1jI0Q/exec';

  var TOKEN_KEY = 'momo_watch_token';
  var OK_KEY = 'momo_auth_ok';          // 上次驗證成功的時間與名稱
  var FRESH_MS = 12 * 3600 * 1000;      // 12 小時內驗證過就先直接顯示，背景再確認
  var GRACE_MS = 7 * 86400 * 1000;      // 連不上後台時，7 天內驗證過仍可看

  function get(k) { try { return localStorage.getItem(k) || ''; } catch (e) { return ''; } }
  function set(k, v) { try { v ? localStorage.setItem(k, v) : localStorage.removeItem(k); } catch (e) {} }
  function okInfo() { try { return JSON.parse(get(OK_KEY) || 'null'); } catch (e) { return null; } }

  async function call(body) {
    var res = await fetch(API_URL, { method: 'POST', headers: { 'Content-Type': 'text/plain;charset=utf-8' }, body: JSON.stringify(body) });
    return res.json();
  }

  function clear() { set(TOKEN_KEY, ''); set(OK_KEY, ''); }
  function markOk(name) { set(OK_KEY, JSON.stringify({ t: Date.now(), name: name || '' })); }

  function toLogin() {
    var page = location.pathname.split('/').pop() || 'dashboard.html';
    location.replace('watch.html?next=' + encodeURIComponent(page + location.search + location.hash));
  }

  async function logout() {
    if (!confirm('登出後這台裝置需要重新輸入驗證碼，確定嗎？')) return false;
    var tk = get(TOKEN_KEY);
    try { if (tk) await call({ action: 'logout', token: tk }); } catch (e) {}
    clear();
    return true;
  }

  window.momoAuth = {
    API_URL: API_URL, TOKEN_KEY: TOKEN_KEY,
    call: call, clear: clear, markOk: markOk, logout: logout,
    token: function () { return get(TOKEN_KEY); }
  };

  if (window.MOMO_AUTH_PAGE) return;   // 登入頁本身不擋

  // ---------- 一般頁面：未驗證前隱藏 ----------
  var root = document.documentElement;
  root.style.visibility = 'hidden';
  function reveal() { root.style.visibility = ''; }

  function addUserBar(name) {
    function run() {
      var right = document.querySelector('.topbar-right');
      if (!right || document.getElementById('authUser')) return;
      var s = document.createElement('span');
      s.id = 'authUser';
      s.style.cssText = 'display:inline-flex;align-items:center;gap:8px;';
      s.innerHTML = '<span></span><button type="button" style="background:none;border:1px solid rgba(255,255,255,.3);color:#fff;border-radius:6px;padding:3px 9px;font-size:12px;cursor:pointer;font-family:inherit">登出</button>';
      s.firstChild.textContent = name || '';
      s.lastChild.onclick = async function () { if (await logout()) toLogin(); };
      right.appendChild(s);
    }
    if (document.readyState === 'loading') document.addEventListener('DOMContentLoaded', run); else run();
  }

  var token = get(TOKEN_KEY);
  if (!token) { toLogin(); return; }

  var info = okInfo();
  var fresh = info && Date.now() - info.t < FRESH_MS;
  if (fresh) { reveal(); addUserBar(info.name); }

  call({ action: 'list', token: token }).then(function (r) {
    if (r && r.ok) {
      markOk(r.name);
      if (!fresh) { reveal(); addUserBar(r.name); }
    } else if (r && r.auth === false) {
      clear(); toLogin();
    } else {
      throw new Error((r && r.msg) || '驗證失敗');
    }
  }).catch(function () {
    if (fresh) return;
    if (info && Date.now() - info.t < GRACE_MS) { reveal(); addUserBar(info.name); return; }
    document.addEventListener('DOMContentLoaded', function () {
      document.body.innerHTML = '<div style="font:16px sans-serif;padding:60px 16px;text-align:center">無法連線到驗證服務，請稍後重新整理。</div>';
      reveal();
    });
    if (document.readyState !== 'loading') { document.body.innerHTML = '<div style="font:16px sans-serif;padding:60px 16px;text-align:center">無法連線到驗證服務，請稍後重新整理。</div>'; reveal(); }
  });
})();
