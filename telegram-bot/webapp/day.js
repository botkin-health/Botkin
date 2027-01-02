(function () {
  const tg = window.Telegram?.WebApp;
  tg?.expand();
  tg?.ready();

  const state = {
    date: new Date(),  // local date
    data: null,        // last /api/day response
    lastDeleted: null, // for undo
    everLogged: null,  // записывал ли пользователь еду хоть раз (для онбординг-подсказки)
  };

  // Подсказку «Запиши первую еду» показываем только новичкам — тем, у кого ещё
  // нет ни одной записи. Признак: непустой список «часто используемого» или
  // любой день с едой. Запоминаем в localStorage, чтобы не спрашивать API каждый раз.
  const EVER_KEY = 'botkin_ever_logged';
  function markEverLogged() {
    if (state.everLogged) return;
    state.everLogged = true;
    try { localStorage.setItem(EVER_KEY, '1'); } catch (_) {}
  }
  try { if (localStorage.getItem(EVER_KEY) === '1') state.everLogged = true; } catch (_) {}
  if (!state.everLogged) {
    window.API.getFavorites(1)
      .then(favs => {
        if (favs && favs.length) { markEverLogged(); if (state.data) renderSlots(); }
        else if (state.everLogged == null) { state.everLogged = false; if (state.data) renderSlots(); }
      })
      .catch(() => {});
  }

  const FMT = new Intl.DateTimeFormat('ru-RU', { weekday: 'long', day: 'numeric', month: 'long' });
  const SLOT_LABEL = { breakfast: 'Завтрак', lunch: 'Обед', snack: 'Перекусы', dinner: 'Ужин' };
  const SLOT_ICON = { breakfast: 'sunrise', lunch: 'sun', snack: 'apple', dinner: 'moon' };

  function toISO(d) {
    const y = d.getFullYear(), m = String(d.getMonth() + 1).padStart(2, '0'),
          dd = String(d.getDate()).padStart(2, '0');
    return `${y}-${m}-${dd}`;
  }
  function sameDay(a, b) { return toISO(a) === toISO(b); }
  function daysDiff(a, b) {
    const ms = (new Date(toISO(b))) - (new Date(toISO(a)));
    return Math.round(ms / 86400000);
  }

  function dayLabelText(d) {
    const s = FMT.format(d);
    return s.charAt(0).toUpperCase() + s.slice(1);
  }

  // API client lives in api.js → window.API
  const API = window.API;

  // showAlert ничего не возвращает, поэтому «showAlert?.() ?? alert()» показывал два окна подряд.
  function notify(text) {
    if (tg?.showAlert) { try { tg.showAlert(text); return; } catch (_) { /* старый клиент */ } }
    alert(text);
  }

  // Ответ сервера «422 {"detail":"…"}» → человеческий текст. Наши тексты — строки на русском.
  function errorText(e, fallback) {
    if (/^40[13]\b/.test(e.message)) return 'Сессия закончилась. Закрой приложение и открой его из чата снова.';
    try {
      const detail = JSON.parse(e.message.slice(e.message.indexOf('{'))).detail;
      if (typeof detail === 'string' && /[а-яё]/i.test(detail)) return detail;
    } catch (_) { /* не JSON: обрыв сети или ответ прокси */ }
    return fallback;
  }

  // true — день на экране свежий.
  async function loadDay() {
    try {
      state.data = await API.getDay(toISO(state.date));
      if (state.data.meals && state.data.meals.length) markEverLogged();
      render();
      return true;
    } catch (e) {
      console.error(e);
      document.getElementById('slots-container').innerHTML =
        `<div class="load-error">${/^40[13]\b/.test(e.message)
          ? 'Сессия закончилась. Закрой приложение и открой его из чата снова.'
          : 'Не удалось загрузить день. Проверь интернет и попробуй ещё раз.'}</div>`;
      return false;
    }
  }

  function setDate(d) {
    state.date = d;
    updateSwitcher();
    loadDay();
  }

  function updateSwitcher() {
    const d = state.date, today = new Date();
    const lbl = document.getElementById('day-label');
    if (lbl) lbl.textContent = dayLabelText(d);
    const nextBtn = document.getElementById('next-day');
    if (nextBtn) nextBtn.disabled = daysDiff(today, d) >= 7;
    const picker = document.getElementById('date-picker');
    if (picker) picker.value = toISO(d);
  }

  // Wire up controls
  document.getElementById('prev-day').addEventListener('click', () => {
    const d = new Date(state.date); d.setDate(d.getDate() - 1); setDate(d);
  });
  document.getElementById('next-day').addEventListener('click', () => {
    if (document.getElementById('next-day').disabled) return;
    const d = new Date(state.date); d.setDate(d.getDate() + 1); setDate(d);
  });
  // iOS WebView не поддерживает showPicker() у скрытого input — поэтому input
  // лежит прозрачным слоем поверх даты (day.css) и тап открывает нативный выбор.
  // На десктопе дополнительно зовём showPicker().
  document.getElementById('date-picker').addEventListener('click', (e) => {
    try { e.currentTarget.showPicker?.(); } catch (_) { /* нет пользовательского жеста */ }
  });
  document.getElementById('date-picker').addEventListener('change', (e) => {
    if (e.target.value) setDate(new Date(e.target.value + 'T00:00:00'));
  });

  // Render functions defined in Task 11 / 12.
  function render() {
    if (!state.data) return;
    renderBudgetBanner();
    renderSlots();
    renderFooter();
  }

  const icon = (name, cls = '') => `<svg class="ic ${cls}"><use href="#i-${name}"/></svg>`;

  const slotIcon = slot => `<span class="slot-ic" data-slot="${slot}">${icon(SLOT_ICON[slot])}</span>`;

  // Семантика цвета: протеин/клетчатка — «больше лучше», ккал/жиры/углеводы —
  // «не перебрать». Возвращает имя токена из theme.css.
  function macroTone(val, goal, moreIsBetter) {
    const pct = Math.round(((val || 0) / goal) * 100);
    if (moreIsBetter) return pct >= 85 ? 'ok' : pct >= 60 ? 'warn' : 'bad';
    return pct <= 100 ? 'ok' : pct <= 115 ? 'warn' : 'bad';
  }

  function renderBudgetBanner() {
    const { totals_day: t, goals: g } = state.data;
    const banner = document.getElementById('budget-banner');
    if (!g || g.kcal == null) { banner.innerHTML = ''; return; }

    const consumed = Math.round(t.kcal || 0);
    const goal = Math.round(g.kcal);
    const diff = goal - consumed;
    const isOver = diff < 0;
    // Прошедший день с частичным Garmin-синком: цель оценочная (по среднему),
    // вердикт «перебор» по мусорным данным не выносим — нейтральный стиль и «≈».
    const incomplete = !!g.data_incomplete;
    const tone = incomplete ? 'warn' : isOver ? 'bad' : diff / goal < 0.15 ? 'warn' : 'ok';

    const heroNum = `${incomplete ? '≈' : ''}${Math.abs(diff)}`;
    // При неполных данных вердикт «перебор/осталось» не выносим — только оценка.
    const heroLabel = incomplete ? 'ккал · оценка' : isOver ? 'ккал перебор' : 'ккал осталось';
    // Широкая шкала: заполнение = съедено / цель; при переборе — вся шкала красная.
    const barPct = goal ? Math.min(100, Math.round((consumed / goal) * 100)) : 0;

    // Строка расхода: БМР · активность (среднее за 14 дн. — входит в цель;
    // сегодняшнее — справочно, приглушено) · режим цели.
    const chips = [];
    if (g.bmr) chips.push(`${icon('flame')}БМР ${g.bmr}`);
    const actToday = g.activity_today;  // null, если за день нет синка часов
    const dayWord = sameDay(state.date, new Date()) ? 'сег' : 'за день';
    const actAvg = g.activity_avg;       // среднее за 14 дней
    if (actAvg) chips.push(`${icon('bolt')}${actAvg} ср${actToday != null ? ` <span class="chip-dim">· ${actToday} ${dayWord}</span>` : ''}`);
    // Без среднего и при нуле за сегодня (часы ещё не синкнулись) чип ничего не сообщает.
    else if (actToday) chips.push(`${icon('bolt')}<span class="chip-dim">${actToday} ${dayWord}</span>`);
    const goalPct = g.deficit_pct ?? g.calorie_goal_pct;
    if (goalPct != null) {
      const mode = goalPct < 0 ? `дефицит ${Math.abs(goalPct)}%` : goalPct > 0 ? `профицит ${goalPct}%` : 'поддержание';
      chips.push(`${icon('target')}${mode}`);
    }
    // Источник цели (адаптивный TDEE) не выводим — деталь живёт в справке.

    const incompleteNote = incomplete
      ? `<div class="hero-note">${icon('alert')}Данные о расходе неполные — итог оценочный</div>` : '';

    banner.innerHTML = `
    <div class="hero-card">
      <div class="hero-top">
        <div><span class="hero-num tone-${tone}">${heroNum}</span><span class="hero-label">${heroLabel}</span></div>
        <div class="hero-total">${consumed} / ${incomplete ? '~' : ''}${goal}</div>
      </div>
      <div class="kcal-track"><div class="kcal-fill tone-${tone}" style="width:${barPct}%"></div></div>
      ${chips.length ? `<div class="hero-chips">${chips.map(c => `<span class="chip">${c}</span>`).join('')}</div>` : ''}
      ${incompleteNote}
    </div>`;
  }

  function renderSlots() {
    const container = document.getElementById('slots-container');
    const SLOTS = ['breakfast', 'lunch', 'snack', 'dinner'];
    // Group meals by slot
    const bySlot = { breakfast: [], lunch: [], snack: [], dinner: [] };
    for (const m of state.data.meals) bySlot[m.slot]?.push(m);

    // Подсказка новичку: какими способами записать еду (без неё люди терялись, см. 16.05.2026).
    const emptyHint = (state.data.meals.length === 0 && state.everLogged === false) ? `
      <div class="empty-hint">
        <div class="empty-hint-title">Запиши первую еду</div>
        <div class="empty-hint-body">Нажми «+» у приёма пищи или пришли в чат:</div>
        <ul class="empty-hint-list">
          <li>${icon('message')}<span><b>Текст</b> — «овсянка 100г, кофе с молоком»</span></li>
          <li>${icon('camera')}<span><b>Фото</b> — тарелки или упаковки</span></li>
          <li>${icon('mic')}<span><b>Голос</b> — наговори голосовое</span></li>
        </ul>
        <div class="empty-hint-foot">Дневник заполнится автоматически.</div>
      </div>` : '';

    container.innerHTML = `${emptyHint}<div class="slots-section">${SLOTS.map(slot => {
      const meals = bySlot[slot];
      if (meals.length === 0) {
        return `
        <div class="slot dim" data-slot="${slot}" data-add="${slot}">
          <div class="slot-left">
            <div class="slot-title">${slotIcon(slot)}${SLOT_LABEL[slot]}</div>
          </div>
          <div class="slot-right">
            ${addButton(slot)}
          </div>
        </div>`;
      }
      // Merge all meals in this slot into one card (items from each preserve their meal_id).
      const expandedKey = `exp:slot:${slot}`;
      const isExpanded = sessionStorage.getItem(expandedKey) === '1';
      const totalKcal = meals.reduce((s, m) => s + (m.totals.kcal || 0), 0);
      const allItems = meals.flatMap(m => m.items);
      const previewText = allItems.map(it => it.name).join(' · ');
      const itemsHtml = isExpanded ? renderMergedItems(slot, meals) : '';
      const hasPlan = meals.some(m => m.status === 'plan');
      const planBadge = hasPlan ? `<span class="badge-plan">${icon('clipboard')}план</span>` : '';
      return `
        <div class="slot ${isExpanded ? 'expanded' : ''}" data-slot="${slot}">
          <div class="slot-header-row" data-toggle="slot:${slot}">
            <div class="slot-left">
              <div class="slot-title">${slotIcon(slot)}${SLOT_LABEL[slot]}${planBadge}</div>
              ${!isExpanded ? `<div class="slot-preview">${escapeHtml(previewText)}</div>` : ''}
            </div>
            <div class="slot-right">
              <div class="slot-meta">${Math.round(totalKcal)}<span class="slot-unit">ккал</span></div>
              ${addButton(slot)}
            </div>
          </div>
          ${isExpanded ? itemsHtml : ''}
        </div>`;
    }).join('')}</div>`;

    container.querySelectorAll('[data-toggle]').forEach(el => {
      el.addEventListener('click', () => {
        const key = `exp:${el.dataset.toggle}`;
        sessionStorage.setItem(key, sessionStorage.getItem(key) === '1' ? '0' : '1');
        renderSlots();
      });
    });
    container.querySelectorAll('[data-add]').forEach(el => {
      el.addEventListener('click', (e) => {
        e.stopPropagation();
        openAddSheet(el.dataset.add);
      });
    });
    container.querySelectorAll('.plan-close').forEach(el => {
      el.addEventListener('click', async (e) => {
        e.stopPropagation();
        const mealId = Number(el.dataset.mealId);
        try {
          await API.patchMealStatus(mealId, 'eaten');
          tg?.HapticFeedback?.notificationOccurred?.('success');
          await loadDay();
        } catch (err) {
          notify(errorText(err, 'Не получилось. Проверь интернет и попробуй ещё раз.'));
        }
      });
    });
    // Swipe + tap: wired in Task 13.
    window.__wireItemGestures?.(container);
  }

  function addButton(slot) {
    return `<button type="button" class="slot-add" data-add="${slot}" aria-label="Добавить в ${SLOT_LABEL[slot].toLowerCase()}">${icon('plus')}</button>`;
  }

  function renderMergedItems(slot, meals) {
    const rows = [];
    for (const meal of meals) {
      for (const it of meal.items) rows.push({ meal, it });
    }
    const itemsHtml = rows.map(({ meal, it }) => {
      const noMacros = it.kcal === 0 && it.p === 0 && it.f === 0 && it.c === 0;
      const warn = noMacros ? `<span class="item-warn">${icon('alert')}</span> ` : '';
      const planCls = meal.status === 'plan' ? ' item-plan' : '';
      return `
      <div class="item${planCls}" data-meal-id="${meal.id}" data-idx="${it.idx}">
        <div class="delete-bg">Удалить</div>
        <div class="item-row">
          <div class="item-name">${warn}${escapeHtml(it.name)}</div>
          <div class="item-kcal">${Math.round(it.kcal)}<span class="slot-unit">ккал</span></div>
          <div class="item-macros">${Math.round(it.weight)} г · Б <b>${it.p}</b> · Ж <b>${it.f}</b> · У <b>${it.c}</b> · Кл <b>${it.fib}</b></div>
        </div>
      </div>`;
    }).join('');
    const planMeals = meals.filter(m => m.status === 'plan');
    const planCloseHtml = planMeals.map(m => `
      <div class="plan-close" data-meal-id="${m.id}">${icon('check')}Съедено целиком — закрыть план</div>`).join('');
    return `
    <div class="items">
      ${itemsHtml}
      ${planCloseHtml}
    </div>`;
  }

  function escapeHtml(s) {
    return String(s).replace(/[&<>"']/g, c => ({
      '&': '&amp;', '<': '&lt;', '>': '&gt;', '"': '&quot;', "'": '&#39;'
    }[c]));
  }

  // БЖУ и клетчатка — закреплённый блок над таббаром (как было на проде), сеткой 2×2.
  function renderFooter() {
    const { totals_day: t, goals: g } = state.data;
    const macros = [
      { label: 'Белки',     cls: 'p',   val: t.p,   goal: g?.protein, more: true  },
      { label: 'Жиры',      cls: 'f',   val: t.f,   goal: g?.fats,    more: false },
      { label: 'Углеводы',  cls: 'c',   val: t.c,   goal: g?.carbs,   more: false },
      { label: 'Клетчатка', cls: 'fib', val: t.fib, goal: g?.fiber,   more: true  },
    ];
    document.getElementById('bars').innerHTML = macros.map(m => {
      const v = Math.round(m.val || 0);
      if (m.goal == null) {
        return `<div class="macro-row"><div class="macro-head"><span>${m.label}</span><span class="macro-val">${v} г</span></div></div>`;
      }
      const pct = Math.min(100, Math.round((v / m.goal) * 100));
      const mt = macroTone(v, m.goal, m.more);
      return `<div class="macro-row">
        <div class="macro-head"><span>${m.label}</span><span class="macro-val"><b class="tone-${mt}">${v}</b> / ${m.goal} г</span></div>
        <div class="macro-track"><div class="macro-fill ${m.cls}" style="width:${pct}%"></div></div>
      </div>`;
    }).join('');
  }

  // Expose for later tasks
  window.__nutri = { state, API, loadDay, render, setDate };

  // ── Добавление еды ──
  // add.items — позиции на экране: {base: {…КБЖУ на baseWeight}, baseWeight, weight}.
  // Пишем ровно то, что человек видит: сервер при сохранении ничего не пересчитывает.
  const add = { slot: null, date: null, items: [], favs: [], busy: false, run: 0 };
  const $ = id => document.getElementById(id);
  const MAX_WEIGHT = 5000;

  const round1 = v => Math.round(v * 10) / 10;
  const weightOk = w => w > 0 && w <= MAX_WEIGHT;
  function scaled(d) {
    const k = weightOk(d.weight) ? d.weight / d.baseWeight : 0;
    const out = { name: d.base.name, weight: round1(d.weight) };
    for (const key of ['kcal', 'p', 'f', 'c', 'fib']) out[key] = round1((d.base[key] || 0) * k);
    if (d.base.drinks) out.drinks = round1(d.base.drinks * k);
    if (d.base.note) out.note = d.base.note;
    return out;
  }
  const toDraft = it => {
    const weight = it.weight > 0 ? it.weight : 100;
    return { base: it, baseWeight: weight, weight };
  };

  function draftMacros(d) {
    const s = scaled(d);
    return `<b>${Math.round(s.kcal)}</b> ккал · Б ${s.p} · Ж ${s.f} · У ${s.c}`;
  }

  function renderDraft() {
    $('add-draft').innerHTML = add.items.map((d, i) => `
      <div class="draft-row" data-i="${i}">
        <div class="draft-name">${escapeHtml(d.base.name)}</div>
        <label class="draft-weight"><input type="number" inputmode="decimal" min="1" max="${MAX_WEIGHT}"
          value="${d.weight}" aria-label="Вес, граммы: ${escapeHtml(d.base.name)}">г</label>
        <button type="button" class="draft-del" aria-label="Убрать ${escapeHtml(d.base.name)}">${icon('x')}</button>
        <div class="draft-macros">${draftMacros(d)}</div>
      </div>`).join('');
    $('add-draft').querySelectorAll('.draft-row').forEach(row => {
      const d = add.items[Number(row.dataset.i)];
      const input = row.querySelector('input');
      input.addEventListener('input', () => {
        d.weight = parseFloat(input.value.replace(',', '.')) || 0;
        input.classList.toggle('bad', !weightOk(d.weight));
        row.querySelector('.draft-macros').innerHTML = draftMacros(d);
        renderSubmit();
      });
      row.querySelector('.draft-del').addEventListener('click', () => {
        if (add.busy) return;
        add.items.splice(add.items.indexOf(d), 1);
        renderDraft();
      });
    });
    $('add-text').placeholder = add.items.length ? 'Ещё что-нибудь?' : 'Например: борщ и два куска хлеба';
    renderSubmit();
  }

  // Одна кнопка: пока есть непосчитанный текст — «Посчитать», иначе — записать.
  function renderSubmit() {
    const btn = $('add-submit');
    const text = $('add-text').value.trim();
    if (add.busy) { btn.disabled = true; btn.textContent = add.busy; return; }
    if (text || !add.items.length) {
      btn.textContent = 'Посчитать';
      btn.disabled = !text;
      return;
    }
    const kcal = Math.round(add.items.reduce((sum, d) => sum + scaled(d).kcal, 0));
    btn.textContent = `Записать в ${SLOT_LABEL[add.slot].toLowerCase()} · ${kcal} ккал`;
    btn.disabled = !add.items.every(d => weightOk(d.weight));
  }

  function setBusy(label) {
    add.busy = label;
    $('add-text').disabled = !!label;
    $('add-draft').querySelectorAll('input').forEach(i => { i.disabled = !!label; });
    renderSubmit();
  }

  function renderFavs() {
    // Продукт без калорий показывать незачем: пусть его посчитает бот.
    const favs = add.favs.filter(f => f.per_100.kcal > 0 || f.per_100.p > 0 || f.per_100.c > 0);
    $('fav-block').style.display = favs.length ? '' : 'none';
    $('fav-list').innerHTML = favs.map((f, i) => `
      <button type="button" class="fav-chip" data-i="${i}">
        <span class="n">${escapeHtml(f.name)}</span>
        <span class="w">${Math.round(f.default_weight)} г · ${Math.round(f.per_100.kcal * f.default_weight / 100)} ккал</span>
      </button>`).join('');
    $('fav-list').querySelectorAll('.fav-chip').forEach(chip => {
      chip.addEventListener('click', () => {
        if (add.busy) return;
        const f = favs[Number(chip.dataset.i)];
        add.items.push({
          base: { name: f.name, ...f.per_100 }, baseWeight: 100,
          weight: Math.min(Math.max(f.default_weight, 1), MAX_WEIGHT),
        });
        $('add-error').textContent = '';
        tg?.HapticFeedback?.selectionChanged?.();
        renderDraft();
      });
    });
  }

  async function openAddSheet(slot) {
    const date = toISO(state.date);
    // Случайно закрыл форму — черновик того же приёма остаётся.
    if (add.slot !== slot || add.date !== date) {
      add.run++; add.busy = false; add.items = [];
      add.slot = slot; add.date = date;
      $('add-text').value = '';
      $('add-error').textContent = '';
      setBusy(false);
    }
    $('add-sheet-title').textContent = sameDay(state.date, new Date())
      ? SLOT_LABEL[slot]
      : `${SLOT_LABEL[slot]}, ${state.date.toLocaleDateString('ru-RU', { day: 'numeric', month: 'long' })}`;
    renderDraft();
    renderFavs();
    $('add-sheet').classList.add('open');
    try {
      add.favs = await API.getFavorites(15);
      renderFavs();
    } catch (e) { console.error(e); }  // без «Недавнего» форма работает
  }

  function closeAddSheet() { $('add-sheet').classList.remove('open'); }

  async function estimateDraft() {
    const run = ++add.run;
    $('add-error').textContent = '';
    setBusy('Считаю…');
    try {
      const { items } = await API.estimateMeal($('add-text').value.trim());
      if (run !== add.run) return;  // форму уже открыли для другого приёма
      add.items.push(...items.map(toDraft));
      $('add-text').value = '';
      setBusy(false);
      renderDraft();
      $('add-sheet').querySelector('.sheet').scrollTop = 0;
    } catch (e) {
      if (run !== add.run) return;
      $('add-error').textContent = errorText(e, 'Не получилось посчитать. Проверь интернет и попробуй ещё раз.');
      setBusy(false);
    }
  }

  async function saveDraft() {
    const run = ++add.run, { slot, date } = add;
    $('add-error').textContent = '';
    setBusy('Записываю…');
    try {
      await API.addItems({ date, slot, items: add.items.map(scaled) });
    } catch (e) {
      if (run !== add.run) return;
      $('add-error').textContent = errorText(e, 'Не получилось записать. Проверь интернет и дневник, потом попробуй ещё раз.');
      setBusy(false);
      return;
    }
    tg?.HapticFeedback?.notificationOccurred?.('success');
    if (run === add.run) { add.slot = null; add.items = []; setBusy(false); closeAddSheet(); }
    sessionStorage.setItem(`exp:slot:${slot}`, '1');  // сразу показать, что записалось
    if (!await loadDay()) notify('Еда записана, но дневник не обновился. Открой его ещё раз, добавлять заново не нужно.');
  }

  $('add-sheet-close').addEventListener('click', closeAddSheet);
  $('add-sheet').addEventListener('click', (e) => { if (e.target.id === 'add-sheet') closeAddSheet(); });
  $('add-text').addEventListener('input', renderSubmit);
  $('add-submit').addEventListener('click', () => {
    if (add.busy) return;
    if ($('add-text').value.trim()) estimateDraft(); else if (add.items.length) saveDraft();
  });

  // Init
  updateSwitcher();
  loadDay();

  // Sync timezone from browser on every open — fire-and-forget, never blocks UI.
  // Uses IANA name (e.g. "Asia/Jerusalem") which handles DST automatically.
  (function () {
    try {
      var tz = Intl.DateTimeFormat().resolvedOptions().timeZone;
      if (tz) API.patchTimezone(tz).catch(function () {});
    } catch (_) {}
  })();

function showSnackbar(text, onUndo) {
  const bar = document.getElementById('snackbar');
  document.getElementById('snackbar-text').textContent = text;
  bar.classList.remove('hidden');
  const undoBtn = document.getElementById('snackbar-undo');
  const handler = async () => { undoBtn.removeEventListener('click', handler); bar.classList.add('hidden'); await onUndo(); };
  undoBtn.addEventListener('click', handler);
  setTimeout(() => { bar.classList.add('hidden'); undoBtn.removeEventListener('click', handler); }, 4000);
}

function wireItemGestures(root) {
  root.querySelectorAll('.item').forEach(el => {
    let startX = 0, currentX = 0, dragging = false;
    const row = el.querySelector('.item-row');
    el.addEventListener('touchstart', (e) => {
      startX = e.touches[0].clientX; dragging = true;
    }, { passive: true });
    el.addEventListener('touchmove', (e) => {
      if (!dragging) return;
      currentX = e.touches[0].clientX - startX;
      if (currentX < 0) row.style.transform = `translateX(${Math.max(currentX, -100)}px)`;
      el.classList.toggle('swiping', currentX < 0);
    }, { passive: true });
    el.addEventListener('touchend', async () => {
      dragging = false;
      if (currentX < -60) {
        await deleteItem(el);
      } else {
        row.style.transform = '';
        el.classList.remove('swiping');
      }
      currentX = 0;
    });
    // Tap to edit weight
    row.addEventListener('click', (e) => {
      if (Math.abs(currentX) > 5) return;  // ignore if this was a swipe
      openEditSheet(el);
    });
  });
}
window.__wireItemGestures = wireItemGestures;

async function deleteItem(el) {
  const mealId = Number(el.dataset.mealId);
  const idx = Number(el.dataset.idx);
  const meal = state.data.meals.find(m => m.id === mealId);
  const slot = el.closest('.slot')?.dataset.slot, date = toISO(state.date);
  try {
    const res = await API.deleteItem({ meal_id: mealId, idx });
    const removed = res.removed;
    tg?.HapticFeedback?.impactOccurred?.('medium');
    showSnackbar(`Удалено: ${removed.name}`, async () => {
      // Возвращаем ту же позицию с теми же числами, в ту же запись.
      try {
        await API.addItems({
          date, slot,
          items: [removed],
          meal_id: mealId, meal_name: meal?.meal_name, meal_time: meal?.meal_time, status: meal?.status || 'eaten',
        });
      } catch (e) { notify(errorText(e, 'Не получилось вернуть. Проверь интернет.')); }
      loadDay();
    });
    loadDay();
  } catch (e) {
    notify(errorText(e, 'Не получилось. Проверь интернет и попробуй ещё раз.'));
  }
}

function openEditSheet(el) {
  const mealId = Number(el.dataset.mealId);
  const idx = Number(el.dataset.idx);
  const meal = state.data.meals.find(m => m.id === mealId);
  const item = meal?.items[idx];
  if (!item) return;
  document.getElementById('edit-sheet-title').textContent = `Изменить: ${item.name}`;
  document.getElementById('edit-weight').value = item.weight;
  document.getElementById('edit-sheet').classList.add('open');
  document.getElementById('edit-submit').onclick = async () => {
    const w = parseFloat(document.getElementById('edit-weight').value);
    if (!w || w <= 0) return;
    try {
      await API.patchWeight({ meal_id: mealId, idx, weight: w });
      document.getElementById('edit-sheet').classList.remove('open');
      tg?.HapticFeedback?.notificationOccurred?.('success');
      loadDay();
    } catch (e) {
      notify(errorText(e, 'Не получилось. Проверь интернет и попробуй ещё раз.'));
    }
  };
  document.getElementById('edit-delete').onclick = async () => {
    document.getElementById('edit-sheet').classList.remove('open');
    await deleteItem(el);
  };
}

document.getElementById('edit-sheet-close').addEventListener('click', () =>
  document.getElementById('edit-sheet').classList.remove('open')
);
document.getElementById('edit-sheet').addEventListener('click', (e) => {
  if (e.target.id === 'edit-sheet') e.target.classList.remove('open');
});
})();
