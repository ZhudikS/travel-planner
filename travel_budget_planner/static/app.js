document.addEventListener('submit', (event) => {
  const form = event.target.closest('form[data-confirm]');
  if (!form) return;
  const question = form.getAttribute('data-confirm');
  if (!window.confirm(question)) event.preventDefault();
});
