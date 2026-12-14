import { useEffect, useState, type FormEvent } from 'react';
import { ApiError, api, errorText, type Account } from './api';
import { TaskDialog } from './TaskDialog';

export type ManagedAccount = Pick<Account, 'id' | 'display_name' | 'role'> & {
  email: string;
  active: boolean;
  enrolled: boolean;
  recovering: boolean;
};
type SecurityProps = { csrf: string; close: () => void; endSession: (message?: string) => void };

export function ChangePassword({ csrf, close, endSession }: SecurityProps) {
  const [busy, setBusy] = useState(false);
  const [error, setError] = useState('');
  async function submit(event: FormEvent<HTMLFormElement>) {
    event.preventDefault();
    const data = new FormData(event.currentTarget);
    if (data.get('password') !== data.get('confirm')) {
      setError('Пароли не совпадают.');
      return;
    }
    setBusy(true);
    setError('');
    try {
      await api('/auth/password/change', { method: 'POST', csrf,
        body: { current_password: data.get('current'), new_password: data.get('password') } });
      endSession('Пароль изменён. Войдите с новым паролем.');
    } catch (e) {
      if (e instanceof ApiError && e.status === 401) endSession();
      else setError(errorText(e));
    } finally { setBusy(false); }
  }
  return <TaskDialog title="Сменить пароль" onClose={() => { if (!busy) close(); }}>
    <section className="panel panel-pad task-panel">
      <h2>Сменить пароль</h2>
      <form className="stack task-form" onSubmit={submit}>
        <p className="form-intro">После смены пароля нужно будет войти заново на всех устройствах.</p>
        <label className="field">Текущий пароль<input name="current" required type="password" autoComplete="current-password" maxLength={128} /></label>
        <label className="field">Новый пароль<input name="password" required type="password" autoComplete="new-password" minLength={12} maxLength={128} placeholder="От 12 до 128 символов" /></label>
        <label className="field">Повторите пароль<input name="confirm" required type="password" autoComplete="new-password" minLength={12} maxLength={128} /></label>
        {error && <p className="error" role="alert">{error}</p>}
        <button className="btn primary" disabled={busy}>Сохранить пароль</button>
      </form>
    </section>
  </TaskDialog>;
}

type Ticket = { recovery_code: string; expires_at: string };

export function ResetTotp({ user, csrf, close, endSession, refresh }: SecurityProps & {
  user: ManagedAccount; refresh: () => void;
}) {
  const [ticket, setTicket] = useState<Ticket | null>(null);
  const [busy, setBusy] = useState(false);
  const [error, setError] = useState('');
  useEffect(() => {
    if (!ticket) return;
    const timeout = setTimeout(close, Math.min(900000, Math.max(0, Date.parse(ticket.expires_at) - Date.now())));
    return () => clearTimeout(timeout);
  }, [ticket, close]);
  async function submit(event: FormEvent<HTMLFormElement>) {
    event.preventDefault();
    const data = new FormData(event.currentTarget);
    setBusy(true);
    setError('');
    try {
      const result = await api<Ticket>(`/admin/users/${user.id}/reset-totp`, {
        method: 'POST', csrf, body: { identity_verified: data.has('verified'), code: data.get('code') },
      });
      setTicket(result);
      refresh();
    } catch (e) {
      if (e instanceof ApiError && e.status === 401) endSession();
      else setError(errorText(e));
    } finally { setBusy(false); }
  }
  return <TaskDialog title="Восстановление доступа" onClose={() => { if (!busy) close(); }}>
    <section className="panel panel-pad task-panel">
      <h2>{ticket ? 'Код выдан' : 'Сбросить TOTP'}</h2>
      <p className="security-target">{user.display_name}<br />{user.email}</p>
      {ticket ? <div className="stack task-form">
        <p role="status">Передайте код лично. Он действует один раз до {new Date(ticket.expires_at).toLocaleTimeString('ru-RU')} и больше не будет показан.</p>
        <label className="field">Код восстановления<input readOnly value={ticket.recovery_code} autoComplete="off" /></label>
        <p className="form-intro">Пользователь входит со своим паролем, вводит этот код и сканирует новый QR-код. Если настройка прервётся, выдайте новый код.</p>
        <button className="btn primary" onClick={close}>Готово</button>
      </div> : <form className="stack task-form" onSubmit={submit}>
        <p className="form-intro">Все сеансы пользователя завершатся. Старый аутентификатор и ранее выданный код перестанут действовать. Новый код действует 15 минут.</p>
        <label className="review-confirm"><input type="checkbox" name="verified" required />Я лично проверил личность владельца аккаунта</label>
        <label className="field">Код администратора<input name="code" required autoComplete="one-time-code" inputMode="numeric" pattern="[0-9]{6}" maxLength={6} placeholder="6 цифр из вашего приложения" /></label>
        {error && <p className="error" role="alert">{error}</p>}
        <button className="btn primary" disabled={busy}>Выдать код</button>
      </form>}
    </section>
  </TaskDialog>;
}
