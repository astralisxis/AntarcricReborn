(() => {
  'use strict';
  const icons = {'wallet-cards':'wallet','layout-grid':'grid','shopping-cart':'bag','sliders-horizontal':'filter','log-in':'arrow','log-out':'exit','user-round':'user','messages-square':'chat','users-round':'users','ticket-percent':'gift','chevron-right':'chev','chevron-down':'down','x':'close','send':'tg','shield-check':'shield','badge-check':'shield','bot':'tg'};
  window.renderAntarcticIcons = () => {
    document.querySelectorAll('[data-lucide]').forEach(node => {
      const svg = document.createElementNS('http://www.w3.org/2000/svg', 'svg');
      const use = document.createElementNS('http://www.w3.org/2000/svg', 'use');
      use.setAttribute('href', '#' + (icons[node.dataset.lucide] || node.dataset.lucide));
      svg.setAttribute('aria-hidden', 'true');
      svg.append(use);
      node.replaceWith(svg);
    });
  };
  window.renderAntarcticIcons();
  const menu = document.getElementById('nav');
  const burger = document.querySelector('.burger');
  const setMenu = open => {
    menu?.classList.toggle('open', open);
    burger?.setAttribute('aria-expanded', String(open));
    burger?.setAttribute('aria-label', open ? 'Закрыть меню' : 'Открыть меню');
  };
  burger?.addEventListener('click', () => setMenu(!menu.classList.contains('open')));
  document.addEventListener('click', event => {
    if (menu?.classList.contains('open') && !event.target.closest('.burger')) setMenu(false);
    if (event.target.closest('[data-top]')) {
      event.preventDefault();
      scrollTo({top:0, behavior:matchMedia('(prefers-reduced-motion:reduce)').matches ? 'auto' : 'smooth'});
    }
  });
  document.addEventListener('keydown', event => {
    if (event.key === 'Escape' && menu?.classList.contains('open')) {setMenu(false);burger.focus();}
  });
  const terms = document.getElementById('terms-dialog');
  document.querySelectorAll('[data-terms]').forEach(button => button.addEventListener('click', () => terms?.showModal()));
  terms?.querySelector('[data-close-terms]')?.addEventListener('click', () => terms.close());
  terms?.addEventListener('click', event => {
    if (event.target !== terms) return;
    const bounds = terms.getBoundingClientRect();
    if (event.clientX < bounds.left || event.clientX > bounds.right || event.clientY < bounds.top || event.clientY > bounds.bottom) terms.close();
  });
  document.querySelector('[data-bot-unavailable]')?.addEventListener('click', () => {
    let notice = document.getElementById('bot-notice');
    if (!notice) {
      notice = document.createElement('dialog');
      notice.id = 'bot-notice';
      notice.setAttribute('aria-label', 'Telegram-бот');
      notice.innerHTML = '<button class="close" type="button" aria-label="Закрыть">×</button><h2>Telegram-бот</h2><p>Переход в бота временно недоступен. Вы можете открыть каталог на сайте.</p><a class="btn primary" href="/login">Открыть каталог</a>';
      notice.querySelector('button').addEventListener('click', () => notice.close());
      document.body.append(notice);
    }
    notice.showModal();
  });
  if (document.querySelector('[data-account-link]')) {
    fetch('/api/me', {credentials:'same-origin',cache:'no-store'}).then(response => response.ok ? response.json() : null).then(user => {
      if (!user?.authenticated) return;
      document.querySelectorAll('[data-account-link]').forEach(link => {link.href = '/shop';});
      const login = document.querySelector('header [data-account-link]');
      if (login) login.firstChild.textContent = 'Кабинет ';
    }).catch(() => {});
  }
})();
