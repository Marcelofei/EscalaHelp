"""Tracker de TC/RX/MG/DO integrado ao banco e à escala do Hospital HELP."""
from pathlib import Path
from uuid import UUID
from collections import Counter
import datetime as dt
import hashlib
import io
import json
import re
import unicodedata
import zipfile
from urllib.parse import urlencode
from zoneinfo import ZoneInfo

import pandas as pd
import streamlit as st

TZ = ZoneInfo('America/Fortaleza')
DO_OWNER = 'Mariana'
MG_WEEK = [('Segunda', 'Jéssica'), ('Terça', 'Mariana'), ('Quarta', 'Ana Flávia'),
           ('Quinta', 'Otávio'), ('Sexta', 'Marcelo'), ('Sábado', 'Marcelo'), ('Domingo', None)]
RULES = {
    'hosp trauma': ('🔴 Trauma', 2, 'plantao'),
    'hospital de trauma': ('🔴 Trauma', 2, 'plantao'),
    'pronto atendimento': ('🟠 Pronto Atendimento', 2, 'plantao'),
    'urgente': ('🟢 Urgente', 6, 'plantao'),
    'oncologia': ('🔵 Oncologia', 96, 'laudos'),
    'internado': ('🩷 Internado', 6, 'internado'),
    'internacao': ('🩷 Internado', 6, 'internado'),
    '': ('⚪ Rotina', 120, 'laudos'),
}


def normalize(value):
    text = '' if pd.isna(value) else str(value).strip().lower()
    return ''.join(c for c in unicodedata.normalize('NFKD', text)
                   if not unicodedata.combining(c))


def modality_group(value):
    # Combinações DICOM como CT\OT e OT\DX representam um exame,
    # e não exames adicionais por token. OT isolado não é classificado.
    tokens = set(re.split(r'[\\/;,\s]+', str(value).upper().strip()))
    clinical_tokens = tokens - {'OT', 'SR', ''}
    if 'DO' in clinical_tokens:
        return 'DO' if clinical_tokens == {'DO'} else 'DO — conferir'
    mammography = {'MG', 'MMG', 'MAMOGRAFIA'}
    if clinical_tokens & mammography:
        return 'MG' if clinical_tokens <= mammography else 'MG — conferir'
    if not clinical_tokens or not clinical_tokens <= {'CR', 'DX', 'CT'}:
        return None
    ct = 'CT' in clinical_tokens
    rx = bool(clinical_tokens & {'CR', 'DX'})
    if ct and rx:
        return 'TC/RX — conferir'
    return 'TC' if ct else 'RX'


def assigned_performer(record):
    name = record.get('realizante', '')
    return '' if pd.isna(name) else str(name).strip()


def assignment_slot(performed, kind):
    day, clock = performed.date(), performed.time()
    if kind == 'laudos':
        return reporting_slot(performed)
    if clock < dt.time(6, 45):
        return day - dt.timedelta(days=1), 'Noite'
    if clock < dt.time(13):
        return day, 'Manhã'
    if kind == 'internado' or clock >= dt.time(18, 45):
        return day, 'Noite'
    return day, 'Tarde'


def reporting_slot(performed):
    day = performed.date()
    weekday = day.weekday()
    if weekday == 0:
        return day, 'Otávio'
    if weekday == 6:
        return day, 'Domingo — conferir'
    offset = 3 if weekday == 4 else 0 if weekday == 5 else 1
    # Exames excepcionais fora de 07–19h mantêm o responsável
    # do período adjacente, sem transferir para o plantão noturno.
    slot = 'Manhã' if performed.time() < dt.time(13) else 'Tarde'
    return day + dt.timedelta(days=offset), slot


def reporting_owner(performed, shifts, monday_doctor):
    day, slot = reporting_slot(performed)
    if slot == 'Otávio':
        return monday_doctor, f'{day:%d/%m/%Y} · Otávio (fixo)', '' if monday_doctor else 'Otávio não identificado no cadastro ativo'
    if slot == 'Domingo — conferir':
        return None, f'{day:%d/%m/%Y} · Domingo', 'Exame eletivo no domingo — conferir'
    owner = shifts.get((day, slot))
    if not owner:
        # Havendo somente um médico diurno, ele responde pelos dois períodos.
        doctors = {shifts.get((day, period)) for period in ('Manhã', 'Tarde')} - {None, ''}
        if len(doctors) == 1:
            owner = doctors.pop()
    return owner, f'{day:%d/%m/%Y} · {slot} (escala de referência)', '' if owner else 'Sem médico diurno na escala de referência'


def read_upload(filename, content):
    if filename.lower().endswith('.zip'):
        return pd.concat([frame for _,frame in read_upload_frames(filename, content)], ignore_index=True)
    if filename.lower().endswith('.csv'):
        try:
            return pd.read_csv(io.BytesIO(content), sep=None, engine='python', dtype=str)
        except UnicodeDecodeError:
            return pd.read_csv(io.BytesIO(content), sep=None, engine='python', dtype=str, encoding='latin1')
    return pd.read_excel(io.BytesIO(content), dtype=str,
                         engine='xlrd' if filename.lower().endswith('.xls') else 'openpyxl')


def read_upload_frames(filename, content):
    if not filename.lower().endswith('.zip'):
        return [(filename, read_upload(filename, content))]
    frames = []
    with zipfile.ZipFile(io.BytesIO(content)) as archive:
        files = [item for item in archive.infolist() if not item.is_dir()
                 and not item.filename.startswith('__MACOSX/')
                 and not item.filename.rsplit('/',1)[-1].startswith('._')
                 and item.filename.lower().endswith(('.xls','.xlsx','.csv'))]
        if not files:
            raise ValueError('O ZIP não contém planilhas XLS, XLSX ou CSV.')
        if any(item.file_size > 30_000_000 for item in files) or sum(item.file_size for item in files) > 100_000_000:
            raise ValueError('Limite do ZIP: 30 MB por planilha e 100 MB no total descompactado.')
        for item in files:
            name = f'{filename} / {item.filename}'
            try:
                frames.append((name, read_upload(item.filename, archive.read(item))))
            except Exception as exc:
                raise ValueError(f'{name}: {exc}') from exc
    return frames


def merge_uploads(files):
    """Valida todas as fontes antes da gravação e preserva a origem de cada linha."""
    combined, excluded, duplicates, sheet_count = [], 0, 0, 0
    matched = {}
    for filename, content in files:
        for source, frame in read_upload_frames(filename, content):
            sheet_count += 1
            try:
                records, skipped = prepare_records(frame)
            except Exception as exc:
                raise ValueError(f'{source}: {exc}') from exc
            excluded += skipped
            occurrences = Counter()
            for record in records:
                origin = {'arquivo':source, 'linha':record['linha']}
                record['origens'] = [origin]
                key = tuple(record[field].strip() for field in
                            ('id','acesso','paciente','exame','modalidade','modalidade_origem','prioridade','realizacao','realizante'))
                # Só unifica linhas idênticas entre fontes que possuam ID/acesso.
                # Repetições dentro da mesma fonte e exames distintos são preservados.
                if key[0] or key[1]:
                    occurrence = occurrences[key]
                    occurrences[key] += 1
                    prior = matched.setdefault(key, [])
                    if occurrence < len(prior):
                        prior[occurrence]['origens'].append(origin)
                        duplicates += 1
                        continue
                    prior.append(record)
                combined.append(record)
    return combined, excluded, duplicates, sheet_count


def reset_import_confirmation():
    st.session_state['tracker_import_confirm'] = False


def prepare_records(frame):
    frame = frame.fillna('').copy()
    frame.columns = [str(c).strip() for c in frame.columns]
    required = {'Prioridade', 'Nome do paciente', 'Data do exame', 'Modalidade', 'Descrição do exame'}
    missing = required - set(frame.columns)
    if missing:
        raise ValueError('Colunas ausentes: ' + ', '.join(sorted(missing)))
    records, excluded = [], 0
    for index, row in frame.iterrows():
        group = modality_group(row['Modalidade'])
        if group is None:
            excluded += 1
            continue
        # A prioridade é sempre a fonte da classificação; convênio não a altera.
        records.append({
            'linha': int(index) + 2, 'id': str(row.get('ID', '')),
            'acesso': str(row.get('Accession Nº', '')),
            'paciente': str(row['Nome do paciente']),
            'exame': str(row['Descrição do exame']), 'modalidade': group,
            'modalidade_origem': str(row['Modalidade']),
            'realizante': str(row.get('Realizante', '')).strip(),
            'prioridade': str(row['Prioridade']),
            'realizacao': str(row['Data do exame']),
        })
    return records, excluded


def parse_performed(text):
    # Não inventa meia-noite quando o horário não veio na exportação.
    if not re.search(r'\d{1,2}:\d{2}', text):
        return None
    value = pd.to_datetime(text, dayfirst=True, errors='coerce')
    if pd.isna(value):
        return None
    value = value.to_pydatetime()
    return value.replace(tzinfo=TZ) if value.tzinfo is None else value.astimezone(TZ)


def duration(seconds):
    minutes = max(0, int(abs(seconds) // 60))
    days, minutes = divmod(minutes, 1440)
    hours, minutes = divmod(minutes, 60)
    if days:
        return f'{days}d {hours}h {minutes:02d}min'
    if hours:
        return f'{hours}h {minutes:02d}min'
    return f'{minutes}min' if minutes else 'menos de 1 min'


def assignment_keys(records):
    counts = Counter()
    for record in records:
        identity = [record.get(field, '') for field in
                    ('id', 'acesso', 'realizacao', 'paciente', 'exame', 'modalidade')]
        digest = hashlib.sha256(json.dumps(identity, ensure_ascii=False).encode()).hexdigest()
        counts[digest] += 1
        yield f'{digest}-{counts[digest]}'


def doctor_labels(names):
    """Resolve abreviações quando o cadastro e a lista apontam um único nome completo."""
    labels = {}
    by_first = {}
    known = ['Mariana Lellis de Macedo', 'Gabrielle Videres Alves de Almeida', 'Iago Basilio de Sousa']
    for name in [*known, *names]:
        if pd.isna(name):
            continue
        name = ' '.join(str(name).split())
        key = normalize(name)
        if not key:
            continue
        labels.setdefault(key, name)
        if ' ' in key:
            by_first.setdefault(key.split()[0], set()).add(key)
    for first, candidates in by_first.items():
        if first in labels and len(candidates) == 1:
            labels[first] = labels[next(iter(candidates))]
    return labels


def build_tracker(records, shifts, monday_doctor=None, now=None):
    now = now or dt.datetime.now(TZ)
    rows = []
    for record in records:
        # Snapshots antigos podem conter modalidades que saíram do escopo.
        modality = (modality_group(record['modalidade_origem']) if 'modalidade_origem' in record
                    else 'MG' if record['modalidade'] == 'MMG' else record['modalidade'] if record['modalidade'] in ('TC','RX','MG','DO','DO — conferir','TC/RX — conferir','MG — conferir') else None)
        if modality is None:
            continue
        rule = RULES.get(normalize(record['prioridade']))
        performed = parse_performed(record['realizacao'])
        issues = []
        adjustment = record.get('_ajuste')
        owner = adjustment or assigned_performer(record)
        owner_source = 'Realizante do arquivo' if owner else 'Escala'
        if adjustment:
            owner_source = 'Ajuste no Tracker'
        slot_label, deadline, remaining = '', None, None
        if owner == 'Conferir realizante':
            issues.append('Conferir realizante no dispositivo')
        if not rule:
            issues.append('Prioridade não reconhecida')
        if performed is None:
            issues.append('Data/hora inválida ou incompleta')
        elif performed > now:
            issues.append('Realização no futuro')
        if modality.endswith('— conferir'):
            issues.append('Modalidade ambígua')
        if modality == 'DO' and not owner:
            owner = DO_OWNER
            owner_source = 'Agenda de DO'
            slot_label = 'DO · todos os dias'
        if modality == 'MG' and performed and not owner:
            weekday, owner = MG_WEEK[performed.weekday()]
            owner_source = 'Agenda de mamografia'
            slot_label = f'{performed:%d/%m/%Y} · {weekday} · MG'
            if not owner:
                issues.append('Domingo sem responsável na agenda de MG')
        if rule and performed:
            if modality in ('TC', 'RX', 'TC/RX — conferir') and not owner and rule[2] == 'laudos':
                owner, slot_label, issue = reporting_owner(performed, shifts, monday_doctor)
                if issue:
                    issues.append(issue)
            elif modality in ('TC', 'RX', 'TC/RX — conferir') and not owner:
                day, slot = assignment_slot(performed, rule[2])
                slot_label = f'{day:%d/%m/%Y} · {slot}'
                owner = shifts.get((day, slot))
                if not owner:
                    issues.append('Sem médico na escala de plantão')
            deadline = performed + dt.timedelta(hours=rule[1])
            remaining = (deadline - now).total_seconds()
        if issues:
            state = 'Conferir'
        elif remaining < 0:
            state = 'Atrasado'
        else:
            state = 'No prazo'
        time_label = '' if remaining is None else (
            'Atrasado há ' + duration(remaining) if remaining < 0 else
            'Vence agora' if remaining == 0 else 'Faltam ' + duration(remaining))
        rows.append({
            '_chave': record.get('_chave', ''), 'Médico': owner or 'Sem responsável', 'Referência local': record.get('ref', '')[:12],
            'Modalidade': modality,
            'Origem do responsável': owner_source if owner else 'Não identificado',
            'Prioridade': record['prioridade'] or 'Sem prioridade',
            'Categoria': rule[0] if rule else 'Não reconhecida',
            'Realização': record['realizacao'],
            'Vencimento': deadline.strftime('%d/%m/%Y %H:%M') if deadline else '',
            'Situação': state, 'Prazo': time_label, 'Escala de referência': slot_label,
            'Conferência': '; '.join(issues),
            '_segundos': remaining if remaining is not None else float('inf'),
        })
    if not rows:
        return pd.DataFrame()
    return pd.DataFrame(rows).sort_values('_segundos', kind='stable').reset_index(drop=True)


def build_whatsapp_message(recipient, exams, now):
    lines = [f'Bom dia Dr(a). {recipient},', '',
             f'Essas são suas pendências de laudo TC/RX/MG/DO do Hospital HELP — atualização de {now:%d/%m/%Y %H:%M}.',
             'Segue a relação e detalhamento dos exames para liberação:']
    sections = {
        'PRONTO ATENDIMENTO (Prioridade)': {},
        'URGENTE (Prioridade)': {},
        'INTERNOS (Prioridade)': {},
        'HOSP TRAUMA (Prioridade)': {},
        'ELETIVOS': {},
    }
    section_by_priority = {
        'pronto atendimento': 'PRONTO ATENDIMENTO (Prioridade)',
        'urgente': 'URGENTE (Prioridade)',
        'internado': 'INTERNOS (Prioridade)',
        'internacao': 'INTERNOS (Prioridade)',
        'hosp trauma': 'HOSP TRAUMA (Prioridade)',
        'hospital de trauma': 'HOSP TRAUMA (Prioridade)',
        'oncologia': 'ELETIVOS', 'sem prioridade': 'ELETIVOS', '': 'ELETIVOS',
    }
    for _, exam in exams.iterrows():
        day = parse_performed(exam['Realização']).date()
        section = sections[section_by_priority[normalize(exam['Prioridade'])]]
        key = (day, exam['Modalidade'])
        section[key] = section.get(key, 0) + 1
    for title, counts in sections.items():
        lines.extend(['', title])
        if not counts:
            lines.append('Sem pendências.')
        for (day, modality), count in sorted(counts.items(), key=lambda item: (item[0][0], {'TC':0, 'RX':1, 'MG':2, 'DO':3}[item[0][1]])):
            lines.append(f'{day:%d/%m} - {modality} - {count:02d}')
    return '\n'.join(lines)


def ensure_tables(execute_query):
    execute_query('CREATE SCHEMA IF NOT EXISTS help_private')
    execute_query('''CREATE TABLE IF NOT EXISTS help_private.tracker_operational (
        id INTEGER PRIMARY KEY CHECK (id=1), payload TEXT NOT NULL, imported_at TIMESTAMPTZ NOT NULL)''')
    execute_query('''CREATE TABLE IF NOT EXISTS help_private.tracker_imports (
        request_id UUID PRIMARY KEY)''')


class TrackerValidationError(ValueError):
    pass


def validate_operational_rows(rows, doctors):
    keys = {'ref', 'modalidade', 'prioridade', 'realizacao', 'realizante'}
    modalities = {'TC', 'RX', 'MG', 'DO', 'TC/RX — conferir', 'MG — conferir', 'DO — conferir'}
    seen = set()
    if not isinstance(rows, list) or not 0 < len(rows) <= 100000:
        raise TrackerValidationError('Quantidade inválida')
    for index, row in enumerate(rows, 1):
        if not isinstance(row, dict) or set(row) != keys or not all(isinstance(v, str) for v in row.values()):
            raise TrackerValidationError(f'Campos inválidos no exame {index}')
        ref = row['ref']
        if not re.fullmatch('[0-9a-f]{32}', ref) or ref in seen:
            raise TrackerValidationError(f'Referência inválida no exame {index}')
        seen.add(ref)
        if row['modalidade'] not in modalities or row['prioridade'] not in {*RULES, 'conferir'} or row['realizante'] not in doctors:
            raise TrackerValidationError(f'Classificação inválida no exame {index}')
        date = row['realizacao']
        if date and (not re.fullmatch(r'(?:\d{2}/\d{2}/\d{4}|\d{4}-\d{2}-\d{2})[ T]\d{2}:\d{2}(?::\d{2})?', date)):
            raise TrackerValidationError(f'Data inválida no exame {index}')
        if date and not parse_performed(date):
            row['realizacao'] = ''  # Manter o exame para conferência de data.
    return rows


def render_tracker(fetch_data, execute_query, fetch_doctors):
    import streamlit.components.v1 as components
    private_import = components.declare_component('help_local_import', path=str(Path(__file__).with_name('tracker_local')))
    # A navegação em app.py valida o perfil da conta antes de chamar este módulo.
    ensure_tables(execute_query)
    execute_query('''CREATE TABLE IF NOT EXISTS exam_tracker_assignment (
        exam_key TEXT PRIMARY KEY, destination TEXT NOT NULL
    )''')
    st.header('⏱️ Tracker de exames · TC, RX, MG e DO')
    st.caption('Modalidades aceitas: CR, DX, CT, MG e DO. Realizante do arquivo tem prioridade; a escala preenche somente os exames sem realizante.')
    st.caption('Prazos desde a realização · horário de Fortaleza · classificação pela coluna Prioridade.')
    with st.expander('Regras de prazo e responsabilidade'):
        st.table(pd.DataFrame([
            ['Hosp Trauma', '2h', 'Turno da realização'],
            ['Pronto Atendimento', '2h', 'Turno da realização'],
            ['Urgente', '6h', 'Turno da realização'],
            ['Internado', '6h', '06h45–13h: manhã; 13h–24h: noite do dia; madrugada: noite anterior'],
            ['Oncologia', '4 dias corridos', 'Escala diurna conforme regra semanal abaixo'],
            ['Sem prioridade', '5 dias corridos', 'Escala diurna conforme regra semanal abaixo'],
        ], columns=['Prioridade', 'Prazo', 'Responsável']))
    st.caption(f'Agenda de DO: {DO_OWNER}, de segunda a domingo.')
    with st.expander('📅 Agenda de mamografia (MG)'):
        st.table(pd.DataFrame([(day, name or 'Conferir') for day, name in MG_WEEK],
                              columns=['Dia da realização', 'Responsável']))
    docs = fetch_doctors()
    otavios = {int(r['id']): str(r['name']) for _,r in docs.iterrows()
               if r['ativo'] and 'otavio' in re.findall(r'\w+', normalize(r['name']))}
    monday_doctor = next(iter(otavios.values())) if len(otavios) == 1 else None
    with st.expander('📅 Responsáveis por Oncologia e Rotina · TC/RX'):
        st.table(pd.DataFrame([
            ['Segunda', 'Otávio (fixo)'], ['Terça', 'Escala da quarta'],
            ['Quarta', 'Escala da quinta'], ['Quinta', 'Escala da sexta'],
            ['Sexta', 'Escala da segunda seguinte'], ['Sábado', 'Escala do próprio sábado'],
            ['Domingo', 'Sem exames eletivos; ocorrência exige conferência'],
        ], columns=['Dia do exame', 'Escala de referência']))
        st.caption('07h–13h: médico da manhã; 13h–19h: médico da tarde. Antes das 07h permanece com a manhã; após as 19h, com a tarde. Se houver só um médico diurno, ele assume ambos os períodos. A escala manual anterior não participa mais da atribuição.')
        if len(otavios) > 1:
            selected = st.selectbox('Qual Otávio é o responsável fixo da segunda?', [None]+list(otavios),
                                    format_func=lambda x: 'Selecione' if x is None else otavios[x], key='tracker_otavio')
            monday_doctor = otavios.get(selected)
        if monday_doctor:
            st.caption(f'Responsável fixo de segunda: {monday_doctor}.')
    with st.expander('📥 Importar lista de exames pendentes', expanded=True):
        approved = sorted(set(docs['name'].dropna().astype(str)) | set(doctor_labels([]).values())
                          | {name for _, name in MG_WEEK if name} | {DO_OWNER}
                          | {'Tele', 'Repasse', 'Conferir realizante', ''})
        incoming = private_import(doctors=approved, priorities=list(RULES),
                                  rejected=st.session_state.get('tracker_rejected', ''), key='local_tracker_v1', default=None)
        if incoming and incoming.get('request') == st.session_state.get('tracker_rejected'):
            st.error(st.session_state['tracker_error'])
        elif incoming and incoming.get('request') != st.session_state.get('tracker_saved_request'):
            try:
                request_id = str(UUID(incoming['request']))
                clean = validate_operational_rows(incoming['records'], set(approved))
            except (KeyError, TypeError, AttributeError, ValueError) as error:
                reason = str(error) if isinstance(error, TrackerValidationError) else 'Formato da confirmação inválido'
                st.session_state['tracker_error'] = f'{reason}. A lista anterior foi preservada.'
                st.session_state['tracker_rejected'] = incoming.get('request', '')
                st.rerun()
            else:
                execute_query('''WITH accepted AS (
                    INSERT INTO help_private.tracker_imports(request_id) VALUES(%s)
                    ON CONFLICT DO NOTHING RETURNING request_id
                ) INSERT INTO help_private.tracker_operational(id,payload,imported_at)
                    SELECT 1,%s,NOW() FROM accepted
                    ON CONFLICT(id) DO UPDATE SET payload=EXCLUDED.payload, imported_at=EXCLUDED.imported_at''',
                    (request_id, json.dumps(clean, ensure_ascii=False)))
                st.session_state['tracker_saved_request'] = request_id
                st.success('Lista operacional salva.')
    snapshot = fetch_data('SELECT payload,imported_at FROM help_private.tracker_operational WHERE id=1')
    if snapshot.empty:
        st.info('Selecione a exportação completa no leitor local para iniciar a lista operacional.')
        return
    records = json.loads(snapshot.iloc[0]['payload'])
    imported = pd.Timestamp(snapshot.iloc[0]['imported_at']).tz_convert(TZ)
    st.caption(f'Lista operacional importada em {imported:%d/%m/%Y %H:%M}.')
    st.button('🔄 Atualizar prazos e responsáveis', key='tracker_refresh')
    st.caption('Os prazos são recalculados a cada interação ou atualização. Novos laudos exigem uma nova exportação de pendentes.')
    performed = [parse_performed(r['realizacao']) for r in records if not assigned_performer(r)]
    valid_days = [v.date() for v in performed if v]
    shifts = {}
    if valid_days:
        reference_days = [reporting_slot(v)[0] for v in performed if v]
        start = min(valid_days)-dt.timedelta(days=1)
        end = max(valid_days + reference_days)
        data = fetch_data('''SELECT s.shift_date,s.shift_time,COALESCE(d.name,s.doctor_name) AS name
            FROM shift_schedule s LEFT JOIN doctors d ON d.id=s.doctor_id
            WHERE s.shift_date BETWEEN %s AND %s''', (start,end))
        shifts = {(pd.Timestamp(r['shift_date']).date(),r['shift_time']): r['name'] for _,r in data.iterrows()}
    keys = [row['ref'] for row in records]
    saved = fetch_data('SELECT exam_key,destination FROM exam_tracker_assignment WHERE exam_key = ANY(%s)', (keys,))
    adjustments = dict(zip(saved['exam_key'], saved['destination'])) if not saved.empty else {}
    for record, key in zip(records, keys):
        record['_chave'] = key
        record['_ajuste'] = adjustments.get(key)
    now = dt.datetime.now(TZ)
    result = build_tracker(records, shifts, monday_doctor, now)
    if result.empty:
        st.info('A lista não contém exames de TC/RX/MG/DO.')
        return
    labels = doctor_labels([*docs['name'], *result['Médico']])
    def label(name):
        return labels.get(normalize(' '.join(name.split())), name)
    result['Médico'] = result['Médico'].map(label)
    st.caption(f'Prazos calculados em {now:%d/%m/%Y %H:%M:%S}. Contagens por linha consolidada; exames distintos com identificadores repetidos são preservados.')
    a,b,c,d = st.columns(4)
    a.metric('Linhas de TC/RX/MG/DO', len(result))
    b.metric('Atrasados atribuídos', int((result['Situação']=='Atrasado').sum()))
    c.metric('No prazo atribuídos', int((result['Situação']=='No prazo').sum()))
    d.metric('Para conferir', int((result['Situação']=='Conferir').sum()))
    from_file = result['Origem do responsável'].eq('Realizante do arquivo')
    destinations = result['Médico'].map(normalize).str.fullmatch(
        r'tele|tele[ -]?laudos?|telerradiologia|repassad[oa]|repasse'
    )
    assigned = ~destinations & result['Origem do responsável'].ne('Não identificado') & result['Médico'].ne('Conferir realizante')
    result['Atribuição'] = 'Realizante do arquivo'
    result.loc[~from_file, 'Atribuição'] = 'Sugestão da escala'
    result.loc[result['Origem do responsável'].eq('Não identificado'), 'Atribuição'] = 'Sem responsável'
    result.loc[result['Origem do responsável'].eq('Ajuste no Tracker'), 'Atribuição'] = 'Ajuste no Tracker'
    result.loc[destinations, 'Atribuição'] = 'Tele / repasse'
    with st.expander('Ajustar responsável por exame'):
        indexed = result.set_index('_chave')
        def exam_label(key):
            row = indexed.loc[key]
            return f"{row['Referência local']} · {row['Modalidade']} · {row['Realização']} · {row['Médico']}"
        key = st.selectbox('Exame para ajuste', indexed.index.tolist(), format_func=exam_label)
        doctors = {label(str(row['name'])) for _, row in docs.iterrows() if row['ativo']}
        doctors.update(result.loc[assigned, 'Médico'])
        options = list(dict.fromkeys(['Usar atribuição automática', 'Tele', 'Repasse'] + sorted(doctors)))
        current = label(adjustments[key]) if key in adjustments else None
        if current and current not in options:
            options.append(current)
        dest = st.selectbox('Responsável ou destino', options, index=options.index(current) if current else 0,
                            key=f'tracker_dest_{key}')
        if st.button('Salvar ajuste'):
            if dest == options[0]:
                execute_query('DELETE FROM exam_tracker_assignment WHERE exam_key=%s', (key,))
            else:
                execute_query('''INSERT INTO exam_tracker_assignment(exam_key,destination) VALUES (%s,%s)
                    ON CONFLICT(exam_key) DO UPDATE SET destination=EXCLUDED.destination''', (key,dest))
            st.rerun()
    scope = st.selectbox('Origem da atribuição', [
        'Todos os exames', 'Realizante do arquivo', 'Sugestão da escala', 'Ajuste no Tracker', 'Tele / repasse', 'Sem responsável'
    ])
    scoped = result if scope == 'Todos os exames' else result[result['Atribuição'] == scope]
    doctors_in_scope = scoped[assigned.reindex(scoped.index)]
    choices = sorted(doctors_in_scope['Médico'].unique())
    chosen = st.selectbox('Filtrar por médico', ['Todos']+choices, key='tracker_doctor_filter')
    view = scoped if chosen=='Todos' else doctors_in_scope[doctors_in_scope['Médico']==chosen]
    status = st.multiselect('Situação', ['Atrasado','No prazo','Conferir'], default=['Atrasado','No prazo','Conferir'])
    view = view[view['Situação'].isin(status)].drop(columns=['_segundos', '_chave'])
    st.dataframe(view, hide_index=True, use_container_width=True)
    st.download_button('⬇️ Baixar relatório filtrado (CSV)', view.to_csv(index=False).encode('utf-8-sig'),
                       file_name='tracker_exames.csv', mime='text/csv')
    st.download_button('⬇️ Backup da lista e referências de escala (JSON)',
                       json.dumps({'records':records,
                                   'imported_at':str(imported),
                                   'agenda_do':DO_OWNER, 'agenda_mg':dict(MG_WEEK),
                                   'reporting_rule':'Seg Otávio; ter–qui dia seguinte; sex segunda seguinte; sáb próprio dia',
                                   'monday_doctor':monday_doctor,
                                   'shift_references':[{'date':day.isoformat(),'period':period,'doctor':doctor}
                                                       for (day,period),doctor in shifts.items()]},
                                  ensure_ascii=False, default=str, indent=2),
                       file_name='backup_tracker_exames.json', mime='application/json')
    with st.expander('📲 Preparar cobrança no WhatsApp'):
        st.caption('A mensagem reúne as pendências atribuídas pelo arquivo, pela escala ou por ajuste no Tracker. Tele e repasse ficam fora da cobrança individual.')
        eligible = result[assigned & result['Situação'].ne('Conferir')]
        if eligible.empty:
            st.info('Nenhum exame atribuído disponível para cobrança.')
            return
        recipient = st.selectbox('Médico destinatário', sorted(eligible['Médico'].unique()), key='tracker_whatsapp_doctor')
        only_late = st.checkbox('Incluir somente atrasados', value=False)
        group = eligible[eligible['Médico']==recipient]
        if only_late:
            group = group[group['Situação']=='Atrasado']
        late_count = int(group['Situação'].eq('Atrasado').sum())
        st.caption(f'Total na mensagem: {len(group)} · Atrasados: {late_count} · No prazo: {len(group) - late_count}')
        message = build_whatsapp_message(recipient, group, now)
        text = message
        st.code(text, language=None, wrap_lines=True)
        st.download_button('Baixar mensagem (TXT)', text, file_name='mensagem_pendencias.txt', mime='text/plain')
        phone = st.text_input('WhatsApp do médico com código do país e DDD', placeholder='55…', key='tracker_whatsapp_phone')
        digits = re.sub(r'\D','',phone)
        if group.empty:
            st.info('Não há exames para os filtros desta mensagem.')
        elif 10 <= len(digits) <= 15:
            st.link_button('Abrir mensagem no WhatsApp', 'https://wa.me/'+digits+'?'+urlencode({'text':text}))
            st.caption('Confira o destinatário e envie no WhatsApp. Abrir a mensagem não registra entrega.')
        elif phone:
            st.warning('Informe um telefone válido com código do país e DDD.')
