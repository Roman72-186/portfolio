for (const form of document.querySelectorAll('[data-bot-message-form]')) {
    const body = form.elements.body;
    const material = form.elements.material;
    const schedule = form.elements.run_at;
    const sendButton = form.querySelector('[data-bot-send-button]');

    function updateTextValidity() {
        const length = body.value.trim().length;
        if (!length && !material.value) {
            body.setCustomValidity('Введите текст или выберите материал.');
        } else if (material.value && length > 1024) {
            body.setCustomValidity('Сократите подпись к материалу до 1 024 символов.');
        } else {
            body.setCustomValidity('');
        }
    }

    function updateSchedule() {
        if (!schedule) return;
        const inPast = schedule.value && Date.parse(schedule.value + '+03:00') <= Date.now();
        schedule.setCustomValidity(inPast ? 'Укажите время в будущем по Москве.' : '');
        sendButton.textContent = schedule.value ? 'Запланировать' : 'Отправить';
    }

    body.addEventListener('input', updateTextValidity);
    material.addEventListener('change', updateTextValidity);
    schedule?.addEventListener('input', updateSchedule);
    form.addEventListener('submit', (event) => {
        updateTextValidity();
        updateSchedule();
        if (!form.reportValidity()) event.preventDefault();
    });
    updateTextValidity();
    updateSchedule();
}
