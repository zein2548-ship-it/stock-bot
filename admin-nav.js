/* Centralized permission-driven grouped admin navigation & action button visibility (UO-69) */
(function () {
  var _loading = false;

  function ensureGroupedNavStyles() {
    if (document.getElementById("uo69-grouped-nav-css")) return;
    var st = document.createElement("style");
    st.id = "uo69-grouped-nav-css";
    st.textContent =
      "nav.adminnav{overflow:visible!important;position:relative;z-index:40}" +
      "nav.adminnav .adminnav-inner{display:flex;gap:6px;flex-wrap:wrap;align-items:center;position:relative}" +
      ".anav-grp{position:relative;display:inline-block}" +
      ".anav-btn{background:transparent;color:#cbd5e1;border:1px solid rgba(148,163,184,.25);border-radius:8px;padding:6px 10px;font-size:12.5px;font-weight:700;cursor:pointer;white-space:nowrap;font-family:inherit;display:inline-flex;align-items:center;gap:4px}" +
      ".anav-btn:hover,.anav-grp.open .anav-btn{background:#1e293b;color:#fff;border-color:#475569}" +
      ".anav-grp.has-active .anav-btn{background:#1e40af;color:#fff;border-color:#2563eb}" +
      ".anav-menu{display:none;position:absolute;top:calc(100% + 4px);left:0;min-width:220px;max-width:88vw;background:#0f172a;border:1px solid #334155;border-radius:10px;padding:6px;box-shadow:0 12px 28px rgba(0,0,0,.35);z-index:60;flex-direction:column;gap:2px}" +
      ".anav-grp.open .anav-menu{display:flex}" +
      ".anav-menu a{display:block;color:#e2e8f0!important;text-decoration:none;font-size:13px;padding:7px 10px!important;border-radius:6px;white-space:nowrap}" +
      ".anav-menu a:hover{background:#1e293b!important;color:#fff!important}" +
      ".anav-menu a.active{background:#1e40af!important;color:#fff!important;font-weight:700}" +
      "@media(max-width:640px){nav.adminnav{padding:8px 10px}.anav-btn{padding:5px 8px;font-size:12px}}";
    document.head.appendChild(st);
  }

  function closeAllMenus(except) {
    document.querySelectorAll(".anav-grp.open").forEach(function (g) {
      if (g !== except) {
        g.classList.remove("open");
        var b = g.querySelector(".anav-btn");
        if (b) b.setAttribute("aria-expanded", "false");
      }
    });
  }

  if (!window.__UO69_NAV_DOC_BOUND__) {
    window.__UO69_NAV_DOC_BOUND__ = true;
    document.addEventListener("click", function (ev) {
      var target = ev.target;
      if (!target || !target.closest || !target.closest(".anav-grp")) {
        closeAllMenus(null);
      }
    });
    document.addEventListener("keydown", function (ev) {
      if (ev.key === "Escape") closeAllMenus(null);
    });
  }

  function applyPerms(data) {
    if (!data || !data.ok) return;
    window.__ME_PERMS__ = data;
    if (/^(\/pos|\/admin\/(attendance|guide|secretary|chat-archive|backup|pos|pos-settings|companies|wholesale|user-menus))\/?$/.test(window.location.pathname || "") && data.user) {
      var sharedWho = document.getElementById("whoAmI");
      if (sharedWho) {
        sharedWho.textContent = (data.user.full_name || data.user.username || "") +
          (data.user.groupLabel ? " · " + data.user.groupLabel : "");
      }
    }
    var perms = data.permissions || {};
    var navItems = Array.isArray(data.nav) ? data.nav : [];
    var navGroups = Array.isArray(data.nav_groups) ? data.nav_groups : null;
    var curPath = (window.location.pathname || "").replace(/\/+$/, "") || "/";

    // 1. Rebuild shared admin nav (grouped if nav_groups present, else flat)
    var containers = document.querySelectorAll("nav.adminnav .adminnav-inner");
    if (navGroups && navGroups.length > 0) {
      ensureGroupedNavStyles();
      containers.forEach(function (box) {
        box.innerHTML = "";
        navGroups.forEach(function (grp) {
          var items = Array.isArray(grp.items) ? grp.items : [];
          if (!items.length) return;
          var wrap = document.createElement("div");
          wrap.className = "anav-grp";
          wrap.setAttribute("data-nav-group", grp.key || "");

          var btn = document.createElement("button");
          btn.type = "button";
          btn.className = "anav-btn";
          btn.setAttribute("aria-expanded", "false");
          btn.textContent = (grp.label || grp.key) + " ▾";

          var menu = document.createElement("div");
          menu.className = "anav-menu";

          var hasActive = false;
          items.forEach(function (item) {
            var a = document.createElement("a");
            a.href = item.href;
            a.textContent = item.label;
            if (item.desc) a.title = item.desc;
            var itemPath = String(item.href || "").replace(/\/+$/, "") || "/";
            if (itemPath === curPath) {
              a.className = "active";
              a.setAttribute("aria-current", "page");
              hasActive = true;
            }
            menu.appendChild(a);
          });
          if (hasActive) wrap.classList.add("has-active");

          btn.addEventListener("click", function (ev) {
            ev.stopPropagation();
            var willOpen = !wrap.classList.contains("open");
            closeAllMenus(willOpen ? wrap : null);
            wrap.classList.toggle("open", willOpen);
            btn.setAttribute("aria-expanded", willOpen ? "true" : "false");
          });

          wrap.appendChild(btn);
          wrap.appendChild(menu);
          box.appendChild(wrap);
        });
      });
    } else {
      containers.forEach(function (box) {
        box.innerHTML = "";
        navItems.forEach(function (item) {
          var a = document.createElement("a");
          a.href = item.href;
          a.textContent = item.label;
          if (item.desc) a.title = item.desc;
          var itemPath = String(item.href || "").replace(/\/+$/, "") || "/";
          if (itemPath === curPath) {
            a.className = "active";
            a.setAttribute("aria-current", "page");
          }
          box.appendChild(a);
        });
      });
    }

    // 2. Declarative element hiding via data-perm / data-perm-any
    document.querySelectorAll("[data-perm]").forEach(function (el) {
      var key = el.getAttribute("data-perm");
      var ok = !!perms[key];
      el.hidden = !ok;
      if (!ok) el.style.display = "none";
      else if (el.style.display === "none") el.style.display = "";
    });
    document.querySelectorAll("[data-perm-any]").forEach(function (el) {
      var keys = String(el.getAttribute("data-perm-any") || "")
        .split(",")
        .map(function (k) { return k.trim(); })
        .filter(Boolean);
      var ok = keys.some(function (k) { return !!perms[k]; });
      el.hidden = !ok;
      if (!ok) el.style.display = "none";
      else if (el.style.display === "none") el.style.display = "";
    });

    // 3. Fix forbiddenView fallback link to point to first permitted page
    var fbLink = document.querySelector('#forbiddenView a[href^="/admin/"]');
    if (fbLink && navItems.length > 0) {
      var fallback = navItems.find(function (n) { return n.href !== curPath; }) || navItems[0];
      if (fallback) {
        fbLink.href = fallback.href;
        fbLink.textContent = "← ไปที่หน้า " + fallback.label;
      }
    }

    try {
      window.dispatchEvent(new CustomEvent("me-permissions-loaded", { detail: data }));
    } catch (_) {}
  }

  async function refreshAdminNav() {
    if (_loading) return;
    _loading = true;
    try {
      var resp = await fetch("/api/me/permissions", {
        credentials: "same-origin",
        cache: "no-store",
      });
      if (!resp.ok) return;
      var data = await resp.json();
      applyPerms(data);
    } catch (_) {
      // ignore when not logged in
    } finally {
      _loading = false;
    }
  }

  window.applyAdminNav = applyPerms;
  window.refreshAdminNav = refreshAdminNav;

  function boot() {
    refreshAdminNav();
    ["dashView", "app", "mainView", "mainApp"].forEach(function (id) {
      var el = document.getElementById(id);
      if (!el || typeof MutationObserver === "undefined") return;
      var obs = new MutationObserver(function () {
        if (!el.hidden) refreshAdminNav();
      });
      obs.observe(el, { attributes: true, attributeFilter: ["hidden", "style"] });
    });
  }

  if (document.readyState === "loading") {
    document.addEventListener("DOMContentLoaded", boot);
  } else {
    boot();
  }
})();
