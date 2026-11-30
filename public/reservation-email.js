function reservationEmailRows(r, bankOnly = false) {
    const states = {
        SENT: ['送信済み（メールサーバー受付）', '#176338'],
        ACCEPTED: ['送信済み（メールサーバー受付）', '#176338'],
        PENDING: ['送信待ち', '#974b00'],
        SENDING: ['送信処理中（結果未確認）', '#974b00'],
        ERROR: ['送信エラー', '#ac2929'],
        NOT_CONFIGURED: ['未送信（メール設定が必要）', '#ac2929'],
        REVIEW: ['要確認（自動再送停止）', '#ac2929'],
        UNCONFIRMED: ['送信結果を要確認', '#ac2929'],
        SKIPPED_LEGACY: ['送信対象外（旧請求）', '#666'],
        SKIPPED: ['送信対象外', '#666']
    };
    function row(title, code, sentAt, detail = '') {
        const [label, color] = Object.hasOwn(states, code) ? states[code]
            : [code ? '送信状態を要確認' : '未送信（送信記録なし）', code ? '#ac2929' : '#666'];
        const when = sentAt ? receivedAt(sentAt) : '';
        return `<dt>${title}</dt><dd style="color:${color}">${label}${detail}${when && when !== '—' ? '　' + when : ''}</dd>`;
    }
    const rows = [];
    if (r.payment_method === 'BANK' || r.bank_email_status)
        rows.push(row('振込案内メール', r.bank_email_status));
    if (r.reminder_status || r.reminder_sent_at)
        rows.push(row('未払い再案内メール', r.reminder_status || 'SENT', r.reminder_sent_at));
    if (bankOnly) return rows.join('');
    if (r.status === 'CONFIRMED' || r.confirmation_email_status || r.confirmation_sent_at)
        rows.push(row('予約確定メール', r.confirmation_email_status || (r.confirmation_sent_at && 'SENT'), r.confirmation_sent_at));
    if (r.cancellation_reason === 'PAYMENT_EXPIRED' || r.cancellation_email_status)
        rows.push(row('取消メール', r.cancellation_email_status, r.cancellation_email_sent_at,
            r.cancellation_email_status === 'PENDING' && r.cancellation_email_error ? '（設定・接続を確認）' : ''));
    if (r.time_email_status) rows.push(row('直近の予約時間変更メール', r.time_email_status));
    if (r.invite_email_status) rows.push(row('パスキー登録案内メール', r.invite_email_status));
    return rows.join('');
}
