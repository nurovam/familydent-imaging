import type { Doctor } from './api';
import type { PatientDetails } from './PatientProfiles';

function toIso(value: string) {
  const match = /^(\d{2})\.(\d{2})\.(\d{4})$/.exec(value);
  if (!match) return '';
  const [, day, month, year] = match;
  const iso = `${year}-${month}-${day}`;
  const parsed = new Date(iso);
  if (year === '0000' || Number.isNaN(parsed.getTime()) || parsed.toISOString().slice(0, 10) !== iso) return '';
  return iso <= new Date().toISOString().slice(0, 10) ? iso : '';
}

export function birthDate(data: FormData) {
  return toIso(String(data.get('birth_date')));
}

function validateDate(input: HTMLInputElement) {
  // Leave partial edits alone, including selections and deletion in the middle.
  if (/^\d{8}$/.test(input.value)) {
    input.value = input.value.replace(/^(\d{2})(\d{2})(\d{4})$/, '$1.$2.$3');
  }
  input.setCustomValidity(!input.value || toIso(input.value) ? '' : 'Введите существующую дату рождения в формате ДД.ММ.ГГГГ.');
}

export function BirthField() {
  return <label className="field">Дата рождения
    <input className="profile-date" name="birth_date" inputMode="numeric" autoComplete="off"
      placeholder="ДД.ММ.ГГГГ" required onInput={e => validateDate(e.currentTarget)}
      onBlur={e => validateDate(e.currentTarget)} />
  </label>;
}

export function doctorKey(doctor: Doctor) {
  return `${doctor.id}:${doctor.clinic_id}`;
}

export function doctorName(doctor: Doctor) {
  return `${doctor.display_name} · ${doctor.clinic_name}`;
}

export function referralFor(patient: PatientDetails, doctors: Doctor[]) {
  return doctors.find(d => d.id === patient.referring_doctor_id && d.clinic_id === patient.referring_clinic_id);
}

export function contactData(data: FormData) {
  const [doctor, clinic] = String(data.get('referral') ?? '').split(':');
  return {
    phone: data.get('phone') || null,
    referring_doctor_id: doctor || null,
    referring_clinic_id: clinic || null,
  };
}

export function ContactFields({ doctors, patient }: { doctors: Doctor[]; patient?: PatientDetails }) {
  const referral = patient && referralFor(patient, doctors);
  const unavailable = patient?.referring_doctor_id && !referral;
  return <>
    <label className="field">Телефон
      <input type="tel" name="phone" autoComplete="off" maxLength={32} placeholder="+992 XX XXX XX XX"
        defaultValue={patient?.phone ?? ''} onInput={e => {
          const field = e.currentTarget;
          const number = field.value.trim().replace(/[() -]/g, '');
          field.setCustomValidity(!field.value.trim() || /^\+?[0-9]{7,15}$/.test(number)
            ? '' : 'Введите от 7 до 15 цифр. Можно использовать +, пробелы, скобки и дефисы.');
        }} />
    </label>
    <label className="field">Направивший врач
      <select name="referral" defaultValue={referral ? doctorKey(referral) : unavailable ? 'inactive' : ''}
        onChange={e => e.currentTarget.setCustomValidity('')}
        ref={field => { if (field?.value === 'inactive') field.setCustomValidity('Выберите врача или укажите «Без направления».'); }}>
        {unavailable && <option value="inactive" disabled>Врач недоступен</option>}
        <option value="">Без направления</option>
        {doctors.map(d => <option key={doctorKey(d)} value={doctorKey(d)}>{doctorName(d)}</option>)}
      </select>
    </label>
    <p className="form-intro">Телефон и врач необязательны. Доступ врачу назначается отдельно для каждого исследования.</p>
  </>;
}
