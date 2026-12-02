(() => {
  'use strict';

  const dialog = document.getElementById('deferir-dialog');
  const selectAll = document.getElementById('marcar-todas');
  const batch = document.getElementById('deferir-lote');
  const selection = Array.from(document.querySelectorAll('[data-selecionar-folga]'));
  let processing = false;
  let restorePending = null;

  if (typeof dialog.showModal !== 'function') return;

  function updateSelection() {
    const count = selection.filter(input => input.checked).length;
    selectAll.checked = count === selection.length;
    selectAll.indeterminate = count > 0 && count < selection.length;
    batch.querySelector('[type="submit"]').disabled = processing || count === 0;
    document.getElementById('folgas-selecionadas').textContent =
      count === 1 ? '1 selecionada' : count + ' selecionadas';
  }

  if (batch) {
    document.getElementById('marcar-todas-label').hidden = false;
    selectAll.addEventListener('change', () => {
      selection.forEach(input => { input.checked = selectAll.checked; });
      updateSelection();
    });
    selection.forEach(input => input.addEventListener('change', updateSelection));
    window.addEventListener('pageshow', updateSelection);
    updateSelection();
  }

  function showReview() {
    if (!dialog.open) dialog.showModal();
    dialog.scrollTop = 0;
    dialog.querySelector('[data-fechar-revisao]').focus({ preventScroll: true });
  }

  const fallback = document.getElementById('deferir-review-fallback');
  if (fallback) {
    dialog.append(...fallback.children);
    fallback.remove();
    showReview();
  }

  dialog.addEventListener('click', event => {
    const cancel = event.target.closest('[data-fechar-revisao]');
    if (!cancel) return;
    event.preventDefault();
    if (!processing) dialog.close();
  });
  dialog.addEventListener('cancel', event => {
    if (processing) event.preventDefault();
  });

  document.addEventListener('submit', async event => {
    const form = event.target;
    if (!form.matches('[data-deferir-form]') || event.defaultPrevented) return;
    event.preventDefault();
    if (processing) return;
    if (form === batch && !selection.some(input => input.checked)) return;

    const button = event.submitter || form.querySelector('[type="submit"]');
    const data = new URLSearchParams(new FormData(form));
    if (button.name) data.set(button.name, button.value);
    const originalLabel = button.innerHTML;
    const cancel = form.querySelector('[data-fechar-revisao]');
    processing = true;
    button.disabled = true;
    button.textContent = 'Processando...';
    form.setAttribute('aria-busy', 'true');
    document.querySelector('.revisao-erro')?.remove();
    if (cancel) cancel.setAttribute('aria-disabled', 'true');

    function restore() {
      processing = false;
      button.disabled = false;
      button.innerHTML = originalLabel;
      form.removeAttribute('aria-busy');
      if (cancel) cancel.removeAttribute('aria-disabled');
      if (batch) updateSelection();
    }

    try {
      const response = await fetch(form.action, {
        method: 'POST',
        headers: { Accept: 'application/json' },
        credentials: 'same-origin',
        body: data,
      });
      if (!response.ok || response.redirected) throw new Error('Resposta inesperada');
      const result = await response.json();
      if (result.revisao) {
        dialog.innerHTML = result.revisao;
        showReview();
      } else if (result.redirect) {
        window.location.assign(result.redirect);
        restorePending = restore;
        return;
      } else {
        throw new Error('Resposta inesperada');
      }
    } catch (error) {
      const alert = document.createElement('p');
      alert.className = 'flash warning revisao-erro';
      alert.setAttribute('role', 'alert');
      alert.textContent = 'Não foi possível confirmar o resultado. Atualize a lista antes de reenviar.';
      if (dialog.contains(form)) form.before(alert);
      else document.querySelector('.content-card').before(alert);
    } finally {
      if (!restorePending) restore();
    }
  });

  window.addEventListener('pageshow', () => {
    if (restorePending) {
      restorePending();
      restorePending = null;
    }
  });
})();
