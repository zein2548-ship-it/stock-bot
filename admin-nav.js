/* Centralized permission-driven admin navigation & action button visibility */
(function () {
  var _loading = false;

  function applyPerms(data) {
    if (!data || !data.ok) return;
    window.__ME_PERMS__ = data;
    // Pages whose own code does not populate a user header use the shared identity.
    if (/^(\/pos|\/admin\/(attendance|guide|secretary|chat-archive|backup|pos|pos-settings))\/?$/.test(window.location.pathname || "") && data.user) {
      var sharedWho = document.getElementById("whoAmI");
      if (sharedWho) {
        sharedWho.textContent = (data.user.full_name || data.user.username || "") +
          (data.user.groupLabel ? " · " + data.user.groupLabel : "");
      }
    }
    var perms = data.permissions || {};
    var navItems = Array.isArray(data.nav) ? data.nav : [];
    var curPath = (window.location.pathname || "").replace(/\/+$/, "") || "/";

    // 1. Rebuild shared admin nav with only permitted pages & clear labels
    var containers = document.querySelectorAll("nav.adminnav .adminnav-inner");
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
    // Auto-refresh when SPA login reveals #dashView / #app / #mainView
    ["dashView", "app", "mainView"].forEach(function (id) {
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
