(function () {
  'use strict';

  const pending = new Map();
  const snapshots = new WeakMap();

  function applies(form, submitter) {
    const method = (submitter && submitter.getAttribute('formmethod')) || form.method;
    return method.toLowerCase() === 'post' && form.dataset.submitGuard !== 'off';
  }

  function controls(form) {
    return Array.from(form.elements).filter(function (el) {
      return el.type === 'submit' || el.type === 'image';
    }).map(function (el) {
      return {
        el: el, disabled: el.disabled, html: el.innerHTML, value: el.value,
        className: el.className, busy: el.getAttribute('aria-busy')
      };
    });
  }

  // Capture blocks retries before the page's validation or upload handlers run again.
  document.addEventListener('submit', function (event) {
    const form = event.target;
    if (!(form instanceof HTMLFormElement) || !applies(form, event.submitter)) return;
    if (pending.has(form)) {
      event.preventDefault();
      event.stopImmediatePropagation();
      return;
    }
    snapshots.set(form, {
      controls: controls(form), className: form.className, busy: form.getAttribute('aria-busy')
    });
  }, true);

  // Bubble runs after per-page validations and canceled confirmation dialogs.
  document.addEventListener('submit', function (event) {
    const form = event.target;
    if (event.defaultPrevented || !(form instanceof HTMLFormElement) || !applies(form, event.submitter)) return;

    const state = snapshots.get(form) || {
      controls: controls(form), className: form.className, busy: form.getAttribute('aria-busy')
    };
    state.mirror = null;
    pending.set(form, state);
    form.setAttribute('aria-busy', 'true');

    // Disabled buttons are omitted from POST; keep the chosen action's name/value.
    const submitter = event.submitter;
    if (submitter && submitter.name) {
      state.mirror = document.createElement('input');
      state.mirror.type = 'hidden';
      state.mirror.name = submitter.name;
      state.mirror.value = submitter.value;
      form.appendChild(state.mirror);
    }

    state.controls.forEach(function (item) {
      item.el.disabled = true;
      if (item.el === submitter || (!submitter && !item.disabled)) {
        if (item.el.tagName === 'BUTTON') {
          item.el.textContent = 'Enviando...';
        } else if (item.el.type !== 'image') {
          item.el.value = 'Enviando...';
        }
      }
    });
  });

  // Back/forward cache restores the same DOM, including disabled controls.
  window.addEventListener('pageshow', function () {
    pending.forEach(function (state, form) {
      state.controls.forEach(function (item) {
        item.el.disabled = item.disabled;
        item.el.innerHTML = item.html;
        item.el.value = item.value;
        item.el.className = item.className;
        if (item.busy === null) item.el.removeAttribute('aria-busy');
        else item.el.setAttribute('aria-busy', item.busy);
      });
      form.className = state.className;
      if (state.busy === null) form.removeAttribute('aria-busy');
      else form.setAttribute('aria-busy', state.busy);
      if (state.mirror) state.mirror.remove();
    });
    pending.clear();
  });
})();
