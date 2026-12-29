// Floating Find-in-Page bar: sends queries and step/close requests to main, displays live match counts.
const find = window.ticoFind;
const input = document.getElementById('query');
const count = document.getElementById('count');
const prev = document.getElementById('prev');
const next = document.getElementById('next');
const closeBtn = document.getElementById('close');

function setStepEnabled(enabled) {
  prev.disabled = !enabled;
  next.disabled = !enabled;
}

input.addEventListener('input', () => {
  const value = input.value;
  if (value.length === 0) {
    count.hidden = true;
    count.textContent = '';
    setStepEnabled(false);
  } else {
    setStepEnabled(true);
  }
  find.search(value);
});

document.addEventListener('keydown', (event) => {
  if (event.key === 'Escape') {
    event.preventDefault();
    find.close();
    return;
  }
  if (event.key === 'F3') {
    event.preventDefault();
    if (input.value.length > 0) {
      if (event.shiftKey) find.prev();
      else find.next();
    }
    return;
  }
  if (event.key === 'Enter' && event.target === input && !event.isComposing) {
    event.preventDefault();
    if (input.value.length > 0) {
      if (event.shiftKey) find.prev();
      else find.next();
    }
  }
});

prev.addEventListener('click', () => {
  find.prev();
  input.focus();
});

next.addEventListener('click', () => {
  find.next();
  input.focus();
});

closeBtn.addEventListener('click', () => {
  find.close();
});

find.onFocus(({ query }) => {
  if (typeof query === 'string' && input.value !== query) {
    input.value = query;
  }
  const hasQuery = input.value.length > 0;
  setStepEnabled(hasQuery);
  if (!hasQuery) {
    count.hidden = true;
    count.textContent = '';
  }
  input.focus();
  input.select();
});

find.onResult(({ active, total, query }) => {
  if (query !== input.value) return;
  if (query.length === 0) {
    count.hidden = true;
    count.textContent = '';
    setStepEnabled(false);
    return;
  }
  count.textContent = `${active} / ${total}`;
  count.hidden = false;
  setStepEnabled(total > 0);
});
