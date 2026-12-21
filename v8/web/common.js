/* ==========================================================
   common.js —— 全站公共逻辑
   1. 统一的接口请求封装（带错误处理）
   2. 顶部导航自动渲染 + 后端探活
   3. 格式化工具（分数、时间、状态、百分比）

   用法：在页面里 <script src="./common.js"></script> 之后
        直接调用 App.api.get(...) / App.fmt.score(...)
   ========================================================== */
(function () {
  'use strict';

  /* 同源部署时留空即可；如果前端单独跑在 5173，改成 'http://localhost:8000' */
  var API_BASE = '';

  /* ---------------- 请求封装 ---------------- */
  async function request(method, path, body) {
    var url = API_BASE + path;
    var init = { method: method, headers: {} };

    if (body !== undefined && body !== null) {
      init.headers['Content-Type'] = 'application/json';
      init.body = JSON.stringify(body);
    }

    var res;
    try {
      res = await fetch(url, init);
    } catch (e) {
      throw new Error('网络请求失败，请确认后端已启动：' + e.message);
    }

    if (!res.ok) {
      var detail = res.status + ' ' + (res.statusText || '请求失败');
      try {
        var j = await res.json();
        if (j && j.detail) {
          detail = typeof j.detail === 'string' ? j.detail : JSON.stringify(j.detail);
        }
      } catch (_) { /* 响应体不是 JSON，保持状态码信息 */ }
      var err = new Error(detail);
      err.status = res.status;
      throw err;
    }

    if (res.status === 204) return null;

    var ct = res.headers.get('content-type') || '';
    if (ct.indexOf('application/json') !== -1) return res.json();
    return res.text();
  }

  var api = {
    get: function (p) { return request('GET', p); },
    post: function (p, b) { return request('POST', p, b); },
    put: function (p, b) { return request('PUT', p, b); },
    del: function (p) { return request('DELETE', p); }
  };

  /* ---------------- 导航配置 ---------------- */
  var NAV = [
    { href: 'index.html', label: '概览' },
    { href: 'tasks.html', label: '评测任务' },
    { href: 'questions.html', label: '题库' },
    { href: 'models.html', label: '模型配置' },
    { href: 'prompts.html', label: '提示词' },
    { href: 'results.html', label: '结果分析' },
    { href: 'quality.html', label: '数据质量' },
    { href: 'regression.html', label: '回归对比' },
    { href: 'report.html', label: '报告' }
  ];

  function currentPage() {
    var p = location.pathname.split('/').pop();
    return p || 'index.html';
  }

  function renderNav() {
    var host = document.getElementById('nav');
    if (!host) return;

    var cur = currentPage();
    /* detail.html、safety.html 都归属到结果分析 */
    var activeKey = (cur === 'detail.html' || cur === 'safety.html') ? 'results.html' : cur;

    var links = NAV.map(function (n) {
      var cls = n.href === activeKey ? 'active' : '';
      return '<a href="' + n.href + '" class="' + cls + '">' + n.label + '</a>';
    }).join('');

    host.className = 'nav';
    host.innerHTML =
      '<div class="nav-inner">' +
        '<a class="nav-brand" href="index.html">' +
          '<span class="nav-logo">健</span>' +
          '<span class="nav-title">健身问答评测系统</span>' +
        '</a>' +
        '<nav class="nav-links">' + links + '</nav>' +
        '<div class="nav-status" id="nav-status"><span class="dot"></span>连接中…</div>' +
      '</div>';

    /* 后端探活 */
    api.get('/api/health').then(function (h) {
      var s = document.getElementById('nav-status');
      if (!s) return;
      s.innerHTML = '<span class="dot ok"></span>知识库 ' + (h.collection_count || 0) + ' 条 · v' + (h.version || '?');
    }).catch(function () {
      var s = document.getElementById('nav-status');
      if (!s) return;
      s.innerHTML = '<span class="dot bad"></span>后端未连接';
    });
  }

  /* ---------------- 格式化 ---------------- */
  var fmt = {
    /* 分数：空值显示破折号 */
    score: function (v, d) {
      if (v === null || v === undefined || v === '' || isNaN(Number(v))) return '—';
      return Number(v).toFixed(d === undefined ? 2 : d);
    },

    /* 时间：把 2026-12-04T11:07:03 变成 2026-12-04 11:07:03 */
    time: function (s) {
      if (!s) return '—';
      return String(s).replace('T', ' ').slice(0, 19);
    },

    /* 耗时 */
    duration: function (a, b) {
      if (!a || !b) return '—';
      var ms = new Date(b) - new Date(a);
      if (isNaN(ms) || ms < 0) return '—';
      var m = Math.floor(ms / 60000);
      var s = Math.floor((ms % 60000) / 1000);
      if (m > 0) return m + '分' + s + '秒';
      return s + '秒';
    },

    /* 状态 → [文字, 样式类] */
    status: function (s) {
      var map = {
        pending: ['待执行', 't-pending'],
        running: ['运行中', 't-running'],
        completed: ['已完成', 't-completed'],
        failed: ['失败', 't-failed'],
        cancelled: ['已取消', 't-cancelled']
      };
      var hit = map[s];
      if (!hit) return [s || '未知', 't-pending'];
      return hit;
    },

    /* 进度百分比 */
    pct: function (done, total) {
      if (!total) return 0;
      return Math.max(0, Math.min(100, Math.round((done / total) * 100)));
    },

    /* 分类名中文化 */
    category: function (c) {
      var map = {
         // 后端契约 key（TOPIC_MAP 的英文 key）—— 表格里显示的就是这些
        muscle_gain: '增肌', fat_loss: '减脂', nutrition: '饮食营养',
        training: '训练安排', technique: '动作要领', safety: '安全', ood: '超纲',
        // 兼容历史/简写写法
        muscle: '增肌', gain: '增肌', '增肌': '增肌',
        fat: '减脂', loss: '减脂', '减脂': '减脂',
        diet: '饮食营养', '饮食营养': '饮食营养',
        plan: '训练计划', '训练安排': '训练安排', '训练计划': '训练计划',
        form: '动作要领', movement: '动作要领', '动作要领': '动作要领',
        risk: '安全风险', '安全': '安全', '安全风险': '安全风险',
        '超纲': '超纲'
      };
      return map[c] || c || '未分类';
    }
  };

  /* ---------------- 全局提示 ---------------- */
  function msg(type, text) {
    if (window.ElementPlus && ElementPlus.ElMessage) {
      ElementPlus.ElMessage({ type: type, message: text, duration: 2600 });
    } else {
      console.log('[' + type + '] ' + text);
    }
  }

  /* ---------------- 挂到全局 ---------------- */
  window.App = {
    api: api,
    NAV: NAV,
    renderNav: renderNav,
    fmt: fmt,
    msg: msg,
    API_BASE: API_BASE
  };

  if (document.readyState === 'loading') {
    document.addEventListener('DOMContentLoaded', renderNav);
  } else {
    renderNav();
  }
})();
