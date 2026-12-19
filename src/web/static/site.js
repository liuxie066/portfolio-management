/* Mino Phase 1 client logic (strict CSP compliant, textContent-only DOM updates) */
(function applyInitialTheme() {
  'use strict';
  try {
    var savedTheme = window.localStorage.getItem('mino_web_theme');
    if (savedTheme === 'light' || savedTheme === 'dark') {
      document.documentElement.dataset.theme = savedTheme;
    }
  } catch (_err) {
    /* Ignore storage access restrictions */
  }
})();

document.addEventListener('DOMContentLoaded', function onReady() {
  'use strict';

  var page = document.body ? document.body.dataset.page : '';

  function getActiveTheme() {
    var explicit = document.documentElement.dataset.theme;
    if (explicit === 'light' || explicit === 'dark') {
      return explicit;
    }
    if (window.matchMedia && window.matchMedia('(prefers-color-scheme: dark)').matches) {
      return 'dark';
    }
    return 'light';
  }

  function readMeta(name) {
    var el = document.querySelector('meta[name="' + name + '"]');
    return el ? (el.getAttribute('content') || '') : '';
  }

  async function parseJsonSafe(response) {
    try {
      return await response.json();
    } catch (_err) {
      return null;
    }
  }

  if (page === 'login') {
    initLoginPage();
  } else if (page === 'workspace') {
    initWorkspaceShell();
  }

  function initLoginPage() {
    var video = document.getElementById('bg-video');
    var videoSource = document.getElementById('bg-video-source');
    var form = document.getElementById('login-form');
    var userInput = document.getElementById('username');
    var pwInput = document.getElementById('password');
    var togglePwBtn = document.getElementById('toggle-pw');
    var submitBtn = document.getElementById('submit-btn');
    var noticeArea = document.getElementById('notice-area');
    var noticeText = document.getElementById('notice-text');
    var cooldownTimer = null;

    function fallbackToPoster() {
      if (video) {
        video.classList.add('is-hidden');
        try {
          video.pause();
        } catch (_err) {
          /* Ignore media pause errors */
        }
      }
    }

    if (video) {
      video.addEventListener('error', fallbackToPoster);
    }
    if (videoSource) {
      videoSource.addEventListener('error', fallbackToPoster);
    }

    var reducedMedia = window.matchMedia && window.matchMedia('(prefers-reduced-motion: reduce)');
    if (reducedMedia && reducedMedia.matches) {
      fallbackToPoster();
    } else if (video) {
      try {
        var playPromise = video.play();
        if (playPromise && typeof playPromise.catch === 'function') {
          playPromise.catch(function () {
            /* Autoplay policy may block playback; poster remains visible underneath */
          });
        }
      } catch (_err) {
        fallbackToPoster();
      }
    }

    if (reducedMedia && typeof reducedMedia.addEventListener === 'function') {
      reducedMedia.addEventListener('change', function onMotionChange(ev) {
        if (ev.matches) {
          fallbackToPoster();
        } else if (video) {
          video.classList.remove('is-hidden');
          try {
            var p = video.play();
            if (p && typeof p.catch === 'function') {
              p.catch(function () {});
            }
          } catch (_err) {
            fallbackToPoster();
          }
        }
      });
    }

    function setNotice(kind, message) {
      if (!noticeArea || !noticeText) {
        return;
      }
      noticeArea.classList.remove('notice-info', 'notice-error', 'notice-warn');
      if (!kind) {
        noticeArea.hidden = true;
        noticeText.textContent = '';
        return;
      }
      noticeArea.classList.add('notice-' + kind);
      noticeText.textContent = message;
      noticeArea.hidden = false;
    }

    function clearCooldown() {
      if (cooldownTimer !== null) {
        window.clearInterval(cooldownTimer);
        cooldownTimer = null;
      }
      if (submitBtn) {
        submitBtn.disabled = false;
        submitBtn.textContent = '登 录';
      }
    }

    function startCooldown(seconds, message) {
      clearCooldown();
      var remaining = Number.isFinite(seconds) && seconds > 0 ? Math.ceil(seconds) : 300;
      setNotice('warn', message || '登录失败次数过多，已触发冷却限制，请稍后重试。');
      if (!submitBtn) {
        return;
      }
      submitBtn.disabled = true;
      submitBtn.textContent = '请等待 ' + remaining + ' 秒后重试';
      cooldownTimer = window.setInterval(function tick() {
        remaining -= 1;
        if (remaining <= 0) {
          clearCooldown();
          setNotice(null, '');
          return;
        }
        submitBtn.textContent = '请等待 ' + remaining + ' 秒后重试';
      }, 1000);
    }

    if (togglePwBtn && pwInput) {
      togglePwBtn.addEventListener('click', function onTogglePw() {
        var visible = pwInput.type === 'text';
        pwInput.type = visible ? 'password' : 'text';
        togglePwBtn.setAttribute('aria-pressed', visible ? 'false' : 'true');
        togglePwBtn.setAttribute('aria-label', visible ? '显示密码' : '隐藏密码');
      });
    }

    var params = new URLSearchParams(window.location.search);
    if (params.get('password') === 'changed') {
      setNotice('info', '密码已修改，全部设备会话已失效，请使用新密码重新登录。');
    }

    if (form && userInput && pwInput && submitBtn) {
      form.addEventListener('submit', async function onSubmit(ev) {
        ev.preventDefault();
        if (submitBtn.disabled) {
          return;
        }
        var username = (userInput.value || '').trim();
        var password = pwInput.value || '';
        if (!username || !password) {
          setNotice('error', '请输入用户名和密码。');
          return;
        }

        setNotice(null, '');
        submitBtn.disabled = true;
        submitBtn.textContent = '登录中…';

        try {
          var response = await window.fetch('/login', {
            method: 'POST',
            credentials: 'same-origin',
            headers: { 'Content-Type': 'application/json' },
            body: JSON.stringify({ username: username, password: password }),
          });
          var data = await parseJsonSafe(response);

          if (response.ok) {
            pwInput.value = '';
            window.location.assign('/');
            return;
          }

          if (response.status === 429) {
            var retryHeader = response.headers.get('Retry-After');
            var retrySeconds = retryHeader ? parseInt(retryHeader, 10) : 300;
            startCooldown(
              retrySeconds,
              (data && data.message) ? data.message : '登录失败次数过多，请等待冷却后重试。'
            );
            return;
          }

          submitBtn.disabled = false;
          submitBtn.textContent = '登 录';
          if (response.status === 401) {
            setNotice('error', (data && data.message) ? data.message : '用户名或密码不正确。');
          } else {
            setNotice('error', (data && data.message) ? data.message : '登录请求失败，请稍后重试。');
          }
        } catch (_err) {
          submitBtn.disabled = false;
          submitBtn.textContent = '登 录';
          setNotice('error', '无法连接本地服务，请检查服务状态后重试。');
        }
      });
    }
  }

  function initWorkspaceShell() {
    var csrfToken = readMeta('csrf-token');
    var themeBtn = document.getElementById('workspace-theme-toggle');
    var logoutBtn = document.getElementById('logout-btn');
    var openPwBtn = document.getElementById('open-password-btn');
    var pwDialog = document.getElementById('password-dialog');
    var pwCloseBtn = document.getElementById('pw-close-btn');
    var pwCancelBtn = document.getElementById('pw-cancel-btn');
    var pwForm = document.getElementById('password-form');
    var pwSubmitBtn = document.getElementById('pw-submit-btn');
    var pwNotice = document.getElementById('pw-notice');
    var pwNoticeText = document.getElementById('pw-notice-text');
    var curPwInput = document.getElementById('current-password');
    var newPwInput = document.getElementById('new-password');
    var confirmPwInput = document.getElementById('confirm-password');

    function syncThemeBtn() {
      if (!themeBtn) {
        return;
      }
      themeBtn.textContent = getActiveTheme() === 'dark' ? '浅色外观' : '深色外观';
    }

    if (themeBtn) {
      themeBtn.addEventListener('click', function onToggleTheme() {
        var next = getActiveTheme() === 'dark' ? 'light' : 'dark';
        document.documentElement.dataset.theme = next;
        try {
          window.localStorage.setItem('mino_web_theme', next);
        } catch (_err) {
          /* Ignore storage write restrictions */
        }
        syncThemeBtn();
      });
      syncThemeBtn();
    }

    function setPwNotice(message) {
      if (!pwNotice || !pwNoticeText) {
        return;
      }
      if (!message) {
        pwNotice.hidden = true;
        pwNoticeText.textContent = '';
        return;
      }
      pwNoticeText.textContent = message;
      pwNotice.hidden = false;
    }

    function closePwDialog() {
      if (pwDialog && pwDialog.open) {
        pwDialog.close();
      }
      if (pwForm) {
        pwForm.reset();
      }
      setPwNotice('');
    }

    if (openPwBtn && pwDialog) {
      openPwBtn.addEventListener('click', function onOpenPw() {
        if (pwForm) {
          pwForm.reset();
        }
        setPwNotice('');
        if (typeof pwDialog.showModal === 'function') {
          pwDialog.showModal();
        }
        if (curPwInput) {
          curPwInput.focus();
        }
      });
    }

    if (pwCloseBtn) {
      pwCloseBtn.addEventListener('click', closePwDialog);
    }
    if (pwCancelBtn) {
      pwCancelBtn.addEventListener('click', closePwDialog);
    }

    if (pwForm && curPwInput && newPwInput && confirmPwInput && pwSubmitBtn) {
      pwForm.addEventListener('submit', async function onChangePassword(ev) {
        ev.preventDefault();
        if (pwSubmitBtn.disabled) {
          return;
        }
        var currentPassword = curPwInput.value || '';
        var newPassword = newPwInput.value || '';
        var confirmation = confirmPwInput.value || '';

        if (!currentPassword || !newPassword || !confirmation) {
          setPwNotice('请完整填写当前密码与新密码。');
          return;
        }
        if (newPassword !== confirmation) {
          setPwNotice('两次输入的新密码不一致。');
          return;
        }

        setPwNotice('');
        pwSubmitBtn.disabled = true;
        pwSubmitBtn.textContent = '提交中…';

        try {
          var response = await window.fetch('/api/password', {
            method: 'POST',
            credentials: 'same-origin',
            headers: {
              'Content-Type': 'application/json',
              'X-CSRF-Token': csrfToken,
            },
            body: JSON.stringify({
              current_password: currentPassword,
              new_password: newPassword,
              confirmation: confirmation,
            }),
          });
          var data = await parseJsonSafe(response);

          if (response.ok) {
            window.location.assign('/login?password=changed');
            return;
          }

          if (response.status === 401 && data && data.error_code === 'AUTH_REQUIRED') {
            window.location.assign('/login');
            return;
          }

          pwSubmitBtn.disabled = false;
          pwSubmitBtn.textContent = '确认修改';
          if (response.status === 401 && data && data.error_code === 'INVALID_CREDENTIALS') {
            setPwNotice(data.message || '当前密码不正确。');
          } else {
            setPwNotice((data && data.message) ? data.message : '修改密码失败，请稍后重试。');
          }
        } catch (_err) {
          pwSubmitBtn.disabled = false;
          pwSubmitBtn.textContent = '确认修改';
          setPwNotice('无法连接本地服务，请稍后重试。');
        }
      });
    }

    if (logoutBtn) {
      logoutBtn.addEventListener('click', async function onLogout() {
        logoutBtn.disabled = true;
        try {
          await window.fetch('/api/logout', {
            method: 'POST',
            credentials: 'same-origin',
            headers: {
              'Content-Type': 'application/json',
              'X-CSRF-Token': csrfToken,
            },
            body: '{}',
          });
        } catch (_err) {
          /* Always redirect back to login on logout attempt */
        }
        window.location.assign('/login');
      });
    }
  }
});
