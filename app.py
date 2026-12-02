import streamlit as st
import pandas as pd
import psycopg2
import psycopg2.extras
from psycopg2.pool import ThreadedConnectionPool
import datetime
import calendar
import hashlib
import hmac
import os
import io
import json
import zipfile
import html
import time
from fpdf import FPDF

st.set_page_config(
    page_title="Hospital HELP — Escala de Radiologia",
    layout="wide",
    page_icon="🩻",
    initial_sidebar_state="expanded",
)

TURNOS = ["Manhã", "Tarde", "Noite"]
MESES = ["Janeiro", "Fevereiro", "Março", "Abril", "Maio", "Junho",
         "Julho", "Agosto", "Setembro", "Outubro", "Novembro", "Dezembro"]
DIAS_SEMANA = ["Segunda", "Terça", "Quarta", "Quinta", "Sexta", "Sábado", "Domingo"]
DIAS_SEMANA_CURTO = ["Seg", "Ter", "Qua", "Qui", "Sex", "Sáb", "Dom"]

# =================================================================
# BANCO
# =================================================================
def _database_url():
    db_url = os.environ.get("DATABASE_URL")
    if not db_url:
        try:
            db_url = st.secrets["DATABASE_URL"]
        except Exception:
            pass
    if not db_url:
        st.error("DATABASE_URL ausente nas configurações.")
        st.stop()
    return db_url


@st.cache_resource
def get_db_pool():
    return ThreadedConnectionPool(
        minconn=1,
        maxconn=8,
        dsn=_database_url(),
        options="-c client_encoding=utf8",
        connect_timeout=10,
        # Ajuda o sistema operacional a perceber sockets mortos antes de o app reutilizá-los.
        keepalives=1,
        keepalives_idle=30,
        keepalives_interval=10,
        keepalives_count=3,
        application_name="hospital_help_escala",
    )


_CONNECTION_LOST_MARKERS = (
    "server closed the connection unexpectedly",
    "connection already closed",
    "connection not open",
    "ssl connection has been closed unexpectedly",
    "terminating connection due to administrator command",
    "could not receive data from server",
    "connection reset by peer",
    "eof detected",
    "the database system is starting up",
    "the database system is shutting down",
)


def _is_lost_connection(exc, conn=None):
    """Distingue queda de conexão de erros SQL normais, que não devem ser repetidos."""
    if isinstance(exc, (psycopg2.OperationalError, psycopg2.InterfaceError)):
        return True
    if conn is not None and getattr(conn, "closed", 0):
        return True
    msg = str(exc).lower()
    return any(marker in msg for marker in _CONNECTION_LOST_MARKERS)


def _with_connection(callback, transactional=False):
    """Usa o pool e se recupera de conexões mortas após pausa/restart do Supabase.

    Uma conexão que morreu no servidor pode continuar parecendo aberta no cliente até
    a próxima consulta. Por isso fazemos um SELECT 1 antes do trabalho real e
    descartamos o socket do pool quando a conexão está inválida.
    """
    last_exc = None
    max_attempts = 5

    for attempt in range(max_attempts):
        pool = get_db_pool()
        conn = None
        returned = False
        try:
            conn = pool.getconn()
            if conn is None or getattr(conn, "closed", 1):
                raise psycopg2.InterfaceError("Conexão do pool está fechada.")

            conn.autocommit = not transactional

            # Detecta imediatamente uma conexão que ficou morta no pool.
            with conn.cursor() as ping_cur:
                ping_cur.execute("SELECT 1")

            result = callback(conn)
            if transactional:
                conn.commit()
            return result

        except psycopg2.Error as exc:
            retryable = _is_lost_connection(exc, conn)
            last_exc = exc

            if transactional and conn is not None and not getattr(conn, "closed", 1):
                try:
                    conn.rollback()
                except Exception:
                    retryable = True

            if not retryable:
                raise

            # Nunca devolve uma conexão quebrada ao pool.
            if conn is not None:
                try:
                    pool.putconn(conn, close=True)
                    returned = True
                except Exception:
                    pass

            if attempt < max_attempts - 1:
                # Pequena espera para cobrir restart/wake-up transitório do Supabase.
                time.sleep(min(0.8 * (attempt + 1), 2.5))
                continue
            raise

        finally:
            if conn is not None and not returned:
                try:
                    if not conn.closed:
                        conn.autocommit = True
                    pool.putconn(conn)
                except Exception:
                    try:
                        pool.putconn(conn, close=True)
                    except Exception:
                        pass

    if last_exc:
        raise last_exc


def execute_query(query, params=None):
    def _exec(conn):
        with conn.cursor() as cur:
            cur.execute(query, params)
    _with_connection(_exec)
    st.cache_data.clear()


def execute_transacional(operacoes):
    def _exec(conn):
        with conn.cursor() as cur:
            for query, params in operacoes:
                if isinstance(params, list):
                    if params:
                        psycopg2.extras.execute_values(cur, query, params)
                else:
                    cur.execute(query, params)
    _with_connection(_exec, transactional=True)
    st.cache_data.clear()


def fetch_data(query, params=None):
    def _fetch(conn):
        with conn.cursor() as cur:
            cur.execute(query, params)
            if not cur.description:
                return pd.DataFrame()
            cols = [d[0] for d in cur.description]
            return pd.DataFrame(cur.fetchall(), columns=cols)
    return _with_connection(_fetch)


def _add_constraint_if_missing(table, name, definition):
    execute_query(f"""
    DO $$ BEGIN
      IF NOT EXISTS (SELECT 1 FROM pg_constraint WHERE conname='{name}') THEN
        ALTER TABLE {table} ADD CONSTRAINT {name} {definition};
      END IF;
    END $$;
    """)


@st.cache_resource(show_spinner=False)
def init_db():
    execute_query("""
      CREATE SCHEMA IF NOT EXISTS help_private;
      CREATE TABLE IF NOT EXISTS help_private.accounts (
        login text PRIMARY KEY,
        role text NOT NULL CHECK (role IN ('medico','secretaria','coordenadora','master')),
        verifier text NOT NULL,
        active boolean NOT NULL DEFAULT true
      );
      ALTER TABLE help_private.accounts ENABLE ROW LEVEL SECURITY;
      ALTER TABLE help_private.accounts ADD COLUMN IF NOT EXISTS failures integer NOT NULL DEFAULT 0;
      ALTER TABLE help_private.accounts ADD COLUMN IF NOT EXISTS blocked_until timestamptz;
    """)
    execute_query("""
        CREATE TABLE IF NOT EXISTS doctors (
            id BIGSERIAL UNIQUE,
            name TEXT PRIMARY KEY,
            ativo BOOLEAN DEFAULT TRUE
        );
        CREATE TABLE IF NOT EXISTS shift_schedule (
            shift_date DATE,
            shift_time VARCHAR(10),
            doctor_name TEXT,
            PRIMARY KEY(shift_date, shift_time)
        );
        CREATE TABLE IF NOT EXISTS fixed_schedule_4w (
            week_num INT,
            weekday INT,
            shift_time VARCHAR(10),
            doctor_name TEXT,
            PRIMARY KEY(week_num, weekday, shift_time)
        );
    """)
    execute_query("ALTER TABLE doctors ADD COLUMN IF NOT EXISTS id BIGSERIAL;")
    execute_query("ALTER TABLE doctors ADD COLUMN IF NOT EXISTS ativo BOOLEAN DEFAULT TRUE;")
    execute_query("ALTER TABLE shift_schedule ADD COLUMN IF NOT EXISTS doctor_id BIGINT;")
    execute_query("ALTER TABLE fixed_schedule_4w ADD COLUMN IF NOT EXISTS doctor_id BIGINT;")
    execute_query("""
    DO $$ DECLARE tipo_col TEXT; BEGIN
      SELECT data_type INTO tipo_col FROM information_schema.columns
      WHERE table_name='doctors' AND column_name='ativo' AND table_schema=current_schema();
      IF tipo_col IN ('integer','smallint','bigint') THEN
        ALTER TABLE doctors ALTER COLUMN ativo DROP DEFAULT;
        ALTER TABLE doctors ALTER COLUMN ativo TYPE BOOLEAN USING (ativo <> 0);
        ALTER TABLE doctors ALTER COLUMN ativo SET DEFAULT TRUE;
      END IF;
    END $$;
    """)
    execute_query("UPDATE doctors SET ativo=TRUE WHERE ativo IS NULL;")
    _add_constraint_if_missing("doctors", "uq_doctors_id", "UNIQUE (id)")

    execute_query("""
      INSERT INTO doctors (name, ativo)
      SELECT DISTINCT doctor_name, FALSE FROM shift_schedule
      WHERE doctor_name IS NOT NULL AND BTRIM(doctor_name)<>''
      ON CONFLICT (name) DO NOTHING;
    """)
    execute_query("""
      INSERT INTO doctors (name, ativo)
      SELECT DISTINCT doctor_name, FALSE FROM fixed_schedule_4w
      WHERE doctor_name IS NOT NULL AND BTRIM(doctor_name)<>''
      ON CONFLICT (name) DO NOTHING;
    """)
    execute_query("UPDATE shift_schedule s SET doctor_id=d.id FROM doctors d WHERE s.doctor_id IS NULL AND s.doctor_name=d.name;")
    execute_query("UPDATE fixed_schedule_4w s SET doctor_id=d.id FROM doctors d WHERE s.doctor_id IS NULL AND s.doctor_name=d.name;")

    _add_constraint_if_missing("shift_schedule", "ck_shift_schedule_turno", "CHECK (shift_time IN ('Manhã','Tarde','Noite'))")
    _add_constraint_if_missing("fixed_schedule_4w", "ck_fixed_turno", "CHECK (shift_time IN ('Manhã','Tarde','Noite'))")
    _add_constraint_if_missing("fixed_schedule_4w", "ck_fixed_week", "CHECK (week_num BETWEEN 0 AND 3)")
    _add_constraint_if_missing("fixed_schedule_4w", "ck_fixed_weekday", "CHECK (weekday BETWEEN 0 AND 6)")
    _add_constraint_if_missing("shift_schedule", "fk_shift_doctor", "FOREIGN KEY (doctor_id) REFERENCES doctors(id)")
    _add_constraint_if_missing("fixed_schedule_4w", "fk_fixed_doctor", "FOREIGN KEY (doctor_id) REFERENCES doctors(id)")
    execute_query("CREATE INDEX IF NOT EXISTS idx_shift_schedule_date ON shift_schedule(shift_date);")
    execute_query("CREATE INDEX IF NOT EXISTS idx_shift_schedule_doctor ON shift_schedule(doctor_id, shift_date);")

    execute_query("""
      CREATE TABLE IF NOT EXISTS shift_types (
        name VARCHAR(10) PRIMARY KEY,
        start_time TIME NOT NULL,
        end_time TIME NOT NULL,
        value NUMERIC(12,2) NOT NULL CHECK (value >= 0)
      );
    """)
    execute_query("""
      INSERT INTO shift_types(name,start_time,end_time,value) VALUES
      ('Manhã','07:00','13:00',750),('Tarde','13:00','19:00',750),('Noite','19:00','07:00',1500)
      ON CONFLICT(name) DO NOTHING;
    """)
    execute_query("CREATE TABLE IF NOT EXISTS app_config (key TEXT PRIMARY KEY, value TEXT NOT NULL);")
    today = datetime.date.today()
    monday = today - datetime.timedelta(days=today.weekday())
    execute_query("""
      INSERT INTO app_config(key,value) VALUES('rotation_anchor_date',%s)
      ON CONFLICT(key) DO NOTHING;
    """, (monday.isoformat(),))
    return True


try:
    init_db()
except Exception as e:
    st.error("☁️ O banco está temporariamente indisponível.")
    st.caption("O Supabase pode estar reiniciando ou retomando o projeto. Aguarde alguns segundos e tente novamente.")
    with st.expander("Detalhes técnicos"):
        st.code(str(e))
    if st.button("🔄 Tentar novamente", type="primary", use_container_width=True, key="retry_init_db"):
        st.cache_data.clear()
        st.rerun()
    st.stop()

# =================================================================
# DADOS / REGRAS
# =================================================================
def month_bounds(ano, mes):
    ini = datetime.date(ano, mes, 1)
    fim = datetime.date(ano + 1, 1, 1) if mes == 12 else datetime.date(ano, mes + 1, 1)
    return ini, fim


@st.cache_data(ttl=30, show_spinner=False)
def fetch_doctors():
    return fetch_data("SELECT id,name,ativo FROM doctors ORDER BY ativo DESC,name")


@st.cache_data(ttl=20, show_spinner=False)
def fetch_month_schedule(ano, mes):
    ini, fim = month_bounds(ano, mes)
    return fetch_data("""
      SELECT s.shift_date,s.shift_time,s.doctor_id,COALESCE(d.name,s.doctor_name) AS doctor_name
      FROM shift_schedule s LEFT JOIN doctors d ON d.id=s.doctor_id
      WHERE s.shift_date >= %s AND s.shift_date < %s
      ORDER BY s.shift_date,s.shift_time
    """, (ini, fim))


@st.cache_data(ttl=60, show_spinner=False)
def fetch_fixed_pattern():
    return fetch_data("""
      SELECT f.week_num,f.weekday,f.shift_time,f.doctor_id,COALESCE(d.name,f.doctor_name) AS doctor_name
      FROM fixed_schedule_4w f LEFT JOIN doctors d ON d.id=f.doctor_id
      WHERE f.doctor_id IS NOT NULL
      ORDER BY f.week_num,f.weekday,f.shift_time
    """)


@st.cache_data(ttl=300, show_spinner=False)
def get_shift_types():
    df = fetch_data("SELECT name,start_time,end_time,value FROM shift_types ORDER BY CASE name WHEN 'Manhã' THEN 1 WHEN 'Tarde' THEN 2 ELSE 3 END")
    if not df.empty:
        df['value'] = df['value'].astype(float)
    return df


def month_rotation_weeks(ano, mes):
    """Retorna as semanas visuais do mês, sempre reiniciando o ciclo na Semana 1.

    A primeira linha do calendário do mês é Semana 1, a segunda Semana 2,
    a terceira Semana 3 e a quarta Semana 4. Se o mês ocupar uma quinta
    ou sexta linha, o ciclo reinicia em Semana 1 / Semana 2 dentro do próprio mês.
    """
    cal = calendar.Calendar(firstweekday=calendar.MONDAY)
    return cal.monthdayscalendar(ano, mes)


def rotation_week_for_date(data):
    """Índice 0..3 da semana rotativa dentro do próprio mês."""
    for row_idx, week in enumerate(month_rotation_weeks(data.year, data.month)):
        if data.day in week:
            return row_idx % 4
    raise ValueError(f"Data fora do calendário mensal: {data}")


def build_pattern_assignments(ano, mes, df_fix, anchor=None):
    """Aplica o padrão de 4 semanas reiniciando obrigatoriamente a cada mês.

    O parâmetro ``anchor`` é aceito apenas por compatibilidade com chamadas antigas,
    mas não participa mais do cálculo.
    """
    fix_map = {}
    if not df_fix.empty:
        for _, r in df_fix.iterrows():
            if pd.notna(r.get('doctor_id')):
                fix_map[(int(r['week_num']), int(r['weekday']), r['shift_time'])] = (
                    int(r['doctor_id']), str(r['doctor_name'])
                )

    regs = []
    for row_idx, week_days in enumerate(month_rotation_weeks(ano, mes)):
        pattern_week = row_idx % 4
        for weekday, day in enumerate(week_days):
            if day == 0:
                continue
            dt = datetime.date(ano, mes, day)
            for turno in TURNOS:
                info = fix_map.get((pattern_week, weekday, turno))
                if info:
                    regs.append((dt, turno, info[0], info[1]))
    return regs


def rotation_month_summary(ano, mes):
    """Rótulos explicativos das linhas do calendário e da semana de padrão aplicada."""
    labels = []
    for row_idx, week_days in enumerate(month_rotation_weeks(ano, mes)):
        valid_days = [d for d in week_days if d]
        if not valid_days:
            continue
        inicio, fim = valid_days[0], valid_days[-1]
        semana = (row_idx % 4) + 1
        labels.append((row_idx + 1, semana, inicio, fim))
    return labels


def schedule_to_pivot(df, ano, mes):
    if not df.empty:
        tmp = df.copy()
        tmp['dia'] = pd.to_datetime(tmp['shift_date']).dt.day
        pivot = tmp.pivot(index='shift_time', columns='dia', values='doctor_name').reindex(TURNOS).fillna("")
    else:
        pivot = pd.DataFrame(index=TURNOS)
    for day in range(1, calendar.monthrange(ano, mes)[1] + 1):
        if day not in pivot.columns:
            pivot[day] = ""
    return pivot.reindex(columns=range(1, calendar.monthrange(ano, mes)[1] + 1)).fillna("")


def current_state_from_edits(all_edits, ano, mes):
    rows = []
    for week_idx, (days, ed) in enumerate(all_edits):
        for idx, day in enumerate(days):
            if day <= 0:
                continue
            dt = datetime.date(ano, mes, day)
            for row_idx, turno in enumerate(TURNOS):
                col = f"w{week_idx}_d{idx}"
                nome = str(ed.at[row_idx, col]).strip() if pd.notna(ed.at[row_idx, col]) else ""
                if nome:
                    rows.append((dt, turno, nome))
    return rows


def financial_summary_from_rows(rows, shift_types_df):
    value_map = {r['name']: float(r['value']) for _, r in shift_types_df.iterrows()}
    if not rows:
        return pd.DataFrame(columns=['doctor_name','Manhã','Tarde','Noite','Total_Plantões','Total'])
    df = pd.DataFrame(rows, columns=['shift_date','shift_time','doctor_name'])
    df['valor'] = df['shift_time'].map(value_map).fillna(0.0)
    counts = df.pivot_table(index='doctor_name', columns='shift_time', values='shift_date', aggfunc='count', fill_value=0)
    for t in TURNOS:
        if t not in counts.columns:
            counts[t] = 0
    counts = counts[TURNOS]
    counts['Total_Plantões'] = counts.sum(axis=1)
    counts['Total'] = df.groupby('doctor_name')['valor'].sum()
    return counts.reset_index().sort_values('doctor_name')


def ics_escape(text):
    return str(text).replace('\\','\\\\').replace(';','\\;').replace(',','\\,').replace('\n','\\n')


def generate_ics(df_personal, doctor_name, shift_types_df):
    config = {r['name']: r for _, r in shift_types_df.iterrows()}
    now_utc = datetime.datetime.utcnow().strftime('%Y%m%dT%H%M%SZ')
    lines = ["BEGIN:VCALENDAR","VERSION:2.0","PRODID:-//Hospital HELP//Escala Radiologia//PT-BR","CALSCALE:GREGORIAN"]
    for _, r in df_personal.iterrows():
        if r['shift_time'] not in config:
            continue
        cfg = config[r['shift_time']]
        dt = pd.Timestamp(r['shift_date']).date()
        start_t = cfg['start_time'] if not isinstance(cfg['start_time'], str) else datetime.time.fromisoformat(cfg['start_time'])
        end_t = cfg['end_time'] if not isinstance(cfg['end_time'], str) else datetime.time.fromisoformat(cfg['end_time'])
        start_dt = datetime.datetime.combine(dt, start_t)
        end_date = dt + datetime.timedelta(days=1) if end_t <= start_t else dt
        end_dt = datetime.datetime.combine(end_date, end_t)
        uid = hashlib.sha1(f"{dt}-{r['shift_time']}-{doctor_name}".encode()).hexdigest() + "@hospital-help"
        lines.extend([
            "BEGIN:VEVENT", f"UID:{uid}", f"DTSTAMP:{now_utc}",
            f"DTSTART:{start_dt.strftime('%Y%m%dT%H%M%S')}", f"DTEND:{end_dt.strftime('%Y%m%dT%H%M%S')}",
            f"SUMMARY:{ics_escape('Plantão Radiologia — ' + r['shift_time'])}",
            f"DESCRIPTION:{ics_escape('Hospital HELP — ' + doctor_name)}", "LOCATION:Hospital HELP", "END:VEVENT"
        ])
    lines.append("END:VCALENDAR")
    return "\r\n".join(lines).encode('utf-8')

# =================================================================
# INTERAÇÕES RÁPIDAS DA ESCALA
# =================================================================
def claim_shift_atomic(shift_date, shift_time, doctor_id, doctor_name):
    if not can_edit_scale:
        raise PermissionError('Perfil sem permissão para alterar a escala.')
    def _claim(conn):
        with conn.cursor() as cur:
            cur.execute("""
              INSERT INTO shift_schedule(shift_date,shift_time,doctor_id,doctor_name)
              VALUES(%s,%s,%s,%s)
              ON CONFLICT(shift_date,shift_time) DO NOTHING
              RETURNING doctor_id
            """, (shift_date, shift_time, int(doctor_id), doctor_name))
            if cur.fetchone():
                return True, doctor_name
            cur.execute("""
              SELECT COALESCE(d.name,s.doctor_name) FROM shift_schedule s
              LEFT JOIN doctors d ON d.id=s.doctor_id
              WHERE s.shift_date=%s AND s.shift_time=%s
            """, (shift_date, shift_time))
            row = cur.fetchone()
            return False, row[0] if row else "outro médico"
    result = _with_connection(_claim, transactional=True)
    fetch_month_schedule.clear()
    return result


def replace_occupied_shift_atomic(shift_date, shift_time, expected_owner_id, expected_owner_name, doctor_id, doctor_name, require_active=False):
    if not can_edit_scale:
        raise PermissionError('Perfil sem permissão para alterar a escala.')
    def _replace(conn):
        with conn.cursor() as cur:
            if require_active:
                # Confere o cadastro na mesma transação; não depende só do cache da UI.
                cur.execute("SELECT name FROM doctors WHERE id=%s AND ativo=TRUE FOR SHARE",
                            (int(doctor_id),))
                selected = cur.fetchone()
                if not selected:
                    return False, "O médico selecionado não está mais ativo. Atualize a página."
                selected_name = selected[0]
            else:
                selected_name = doctor_name
            if expected_owner_id is not None and not pd.isna(expected_owner_id):
                cur.execute("""
                  UPDATE shift_schedule SET doctor_id=%s,doctor_name=%s
                  WHERE shift_date=%s AND shift_time=%s AND doctor_id=%s RETURNING doctor_id
                """, (int(doctor_id), selected_name, shift_date, shift_time, int(expected_owner_id)))
            else:
                cur.execute("""
                  UPDATE shift_schedule SET doctor_id=%s,doctor_name=%s
                  WHERE shift_date=%s AND shift_time=%s AND doctor_id IS NULL AND doctor_name=%s RETURNING doctor_id
                """, (int(doctor_id), selected_name, shift_date, shift_time, expected_owner_name))
            if cur.fetchone():
                return True, selected_name
            cur.execute("""
              SELECT COALESCE(d.name,s.doctor_name) FROM shift_schedule s
              LEFT JOIN doctors d ON d.id=s.doctor_id
              WHERE s.shift_date=%s AND s.shift_time=%s
            """, (shift_date, shift_time))
            row = cur.fetchone()
            return False, row[0] if row else "vaga já alterada"
    result = _with_connection(_replace, transactional=True)
    fetch_month_schedule.clear()
    return result


def swap_with_my_shift_atomic(target_date, target_time, target_owner_id, my_date, my_time, my_doctor_id):
    if not can_edit_scale:
        raise PermissionError('Perfil sem permissão para alterar a escala.')
    def _swap(conn):
        with conn.cursor() as cur:
            cur.execute("""
              SELECT shift_date,shift_time,doctor_id,doctor_name FROM shift_schedule
              WHERE (shift_date=%s AND shift_time=%s) OR (shift_date=%s AND shift_time=%s) FOR UPDATE
            """, (target_date, target_time, my_date, my_time))
            rows = cur.fetchall()
            state = {(r[0], r[1]): (r[2], r[3]) for r in rows}
            target = state.get((target_date, target_time)); mine = state.get((my_date, my_time))
            if not target or not mine:
                return False, "Um dos plantões foi alterado antes da confirmação."
            if target_owner_id is not None and not pd.isna(target_owner_id) and target[0] != int(target_owner_id):
                return False, "O plantão escolhido mudou de médico."
            if mine[0] != int(my_doctor_id):
                return False, "Seu plantão escolhido mudou antes da troca."
            cur.execute("UPDATE shift_schedule SET doctor_id=%s,doctor_name=%s WHERE shift_date=%s AND shift_time=%s",
                        (mine[0], mine[1], target_date, target_time))
            cur.execute("UPDATE shift_schedule SET doctor_id=%s,doctor_name=%s WHERE shift_date=%s AND shift_time=%s",
                        (target[0], target[1], my_date, my_time))
            return True, "Troca realizada."
    result = _with_connection(_swap, transactional=True)
    fetch_month_schedule.clear()
    return result

# =================================================================
# BACKUP
# =================================================================
BACKUP_TABLES = {
    'doctors.csv': "SELECT id,name,ativo FROM doctors ORDER BY id",
    'shift_schedule.csv': "SELECT shift_date,shift_time,doctor_id,doctor_name FROM shift_schedule ORDER BY shift_date,shift_time",
    'fixed_schedule_4w.csv': "SELECT week_num,weekday,shift_time,doctor_id,doctor_name FROM fixed_schedule_4w ORDER BY week_num,weekday,shift_time",
    'shift_types.csv': "SELECT name,start_time,end_time,value FROM shift_types ORDER BY name",
    'app_config.csv': "SELECT key,value FROM app_config ORDER BY key",
}


def create_full_backup_zip():
    bio = io.BytesIO()
    with zipfile.ZipFile(bio, 'w', zipfile.ZIP_DEFLATED) as zf:
        zf.writestr('metadata.json', json.dumps({'schema_version':2,'created_at':datetime.datetime.now().isoformat()}, indent=2))
        for filename, query in BACKUP_TABLES.items():
            zf.writestr(filename, fetch_data(query).to_csv(index=False))
    return bio.getvalue()


def restore_backup_zip(uploaded):
    if not master:
        raise PermissionError('Perfil sem permissão para alterar a escala.')
    """Valida o ZIP inteiro antes de substituir qualquer dado."""
    with zipfile.ZipFile(io.BytesIO(uploaded.getvalue()), 'r') as zf:
        missing = set(BACKUP_TABLES) - set(zf.namelist())
        if missing:
            raise ValueError("Backup incompleto: " + ", ".join(sorted(missing)))
        data = {name: pd.read_csv(zf.open(name)) for name in BACKUP_TABLES}

    required = {
        'doctors.csv': {'id','name','ativo'},
        'shift_schedule.csv': {'shift_date','shift_time','doctor_id'},
        'fixed_schedule_4w.csv': {'week_num','weekday','shift_time','doctor_id'},
        'shift_types.csv': {'name','start_time','end_time','value'},
        'app_config.csv': {'key','value'},
    }
    for filename, cols in required.items():
        missing_cols = cols - set(data[filename].columns)
        if missing_cols:
            raise ValueError(f"{filename} sem coluna(s): {', '.join(sorted(missing_cols))}")

    valid_turnos = set(TURNOS)
    for filename in ('shift_schedule.csv','fixed_schedule_4w.csv'):
        turnos = set(data[filename]['shift_time'].dropna().astype(str).unique())
        invalid = turnos - valid_turnos
        if invalid:
            raise ValueError(f"{filename} contém turno(s) inválido(s): {', '.join(sorted(invalid))}")

    docs = [(int(r['id']), str(r['name']).strip(), str(r['ativo']).lower() in ('true','1','t','yes'))
            for _, r in data['doctors.csv'].iterrows()]
    if any(not name for _, name, _ in docs):
        raise ValueError("doctors.csv contém nome vazio.")
    doc_ids = {x[0] for x in docs}

    sched = []
    for _, r in data['shift_schedule.csv'].iterrows():
        did = int(r['doctor_id'])
        if did not in doc_ids:
            raise ValueError(f"shift_schedule.csv referencia doctor_id inexistente: {did}")
        sched.append((pd.to_datetime(r['shift_date']).date(), str(r['shift_time']), did,
                      None if pd.isna(r.get('doctor_name')) else str(r.get('doctor_name'))))

    fixed = []
    for _, r in data['fixed_schedule_4w.csv'].iterrows():
        if pd.isna(r.get('doctor_id')):
            continue
        did = int(r['doctor_id'])
        week_num, weekday = int(r['week_num']), int(r['weekday'])
        if did not in doc_ids:
            raise ValueError(f"fixed_schedule_4w.csv referencia doctor_id inexistente: {did}")
        if not 0 <= week_num <= 3 or not 0 <= weekday <= 6:
            raise ValueError("fixed_schedule_4w.csv contém semana/dia inválido.")
        fixed.append((week_num, weekday, str(r['shift_time']), did,
                      None if pd.isna(r.get('doctor_name')) else str(r.get('doctor_name'))))

    types = []
    for _, r in data['shift_types.csv'].iterrows():
        value = float(r['value'])
        if value < 0:
            raise ValueError("shift_types.csv contém valor negativo.")
        # Também valida o formato dos horários antes de iniciar a transação destrutiva.
        datetime.time.fromisoformat(str(r['start_time']))
        datetime.time.fromisoformat(str(r['end_time']))
        types.append((str(r['name']), str(r['start_time']), str(r['end_time']), value))
    cfg = [(str(r['key']), str(r['value'])) for _, r in data['app_config.csv'].iterrows()]

    execute_transacional([
        ("DELETE FROM shift_schedule", None), ("DELETE FROM fixed_schedule_4w", None), ("DELETE FROM doctors", None),
        ("DELETE FROM shift_types", None), ("DELETE FROM app_config", None),
        ("INSERT INTO doctors(id,name,ativo) VALUES %s", docs),
        ("INSERT INTO shift_schedule(shift_date,shift_time,doctor_id,doctor_name) VALUES %s", sched),
        ("INSERT INTO fixed_schedule_4w(week_num,weekday,shift_time,doctor_id,doctor_name) VALUES %s", fixed),
        ("INSERT INTO shift_types(name,start_time,end_time,value) VALUES %s", types),
        ("INSERT INTO app_config(key,value) VALUES %s", cfg),
        ("SELECT setval(pg_get_serial_sequence('doctors','id'),COALESCE((SELECT MAX(id) FROM doctors),1),true)", None),
    ])


def restore_legacy_schedule_csv(uploaded):
    if not master:
        raise PermissionError('Perfil sem permissão para alterar a escala.')
    """Compatibilidade com o antigo backup CSV contendo apenas a escala."""
    uploaded.seek(0)
    df = pd.read_csv(uploaded)
    required = {'shift_date','shift_time','doctor_name'}
    missing = required - set(df.columns)
    if missing:
        raise ValueError("CSV antigo sem coluna(s): " + ", ".join(sorted(missing)))
    invalid = set(df['shift_time'].dropna().astype(str).unique()) - set(TURNOS)
    if invalid:
        raise ValueError("CSV contém turno(s) inválido(s): " + ", ".join(sorted(invalid)))

    df = df.copy()
    df['doctor_name'] = df['doctor_name'].fillna('').astype(str).str.strip()
    df = df[df['doctor_name'] != '']
    names = sorted(df['doctor_name'].unique().tolist())

    # Primeiro garante os médicos, sem apagar configurações, padrão ou valores.
    for name in names:
        execute_query(
            "INSERT INTO doctors(name,ativo) VALUES(%s,TRUE) ON CONFLICT(name) DO NOTHING",
            (name,)
        )
    docs = fetch_data("SELECT id,name FROM doctors")
    id_by = {str(r['name']): int(r['id']) for _, r in docs.iterrows()}

    rows = []
    seen = set()
    for _, r in df.iterrows():
        dt = pd.to_datetime(r['shift_date']).date()
        turno = str(r['shift_time'])
        key = (dt, turno)
        if key in seen:
            raise ValueError(f"CSV contém plantão duplicado em {dt:%d/%m/%Y} · {turno}.")
        seen.add(key)
        name = str(r['doctor_name'])
        rows.append((dt, turno, id_by[name], name))

    # CSV legado restaura somente a escala, como o backup antigo fazia.
    execute_transacional([
        ("DELETE FROM shift_schedule", None),
        ("INSERT INTO shift_schedule(shift_date,shift_time,doctor_id,doctor_name) VALUES %s", rows),
    ])

# =================================================================
# PDF
# =================================================================
def generate_pdf_semanal(weeks, pivot, resumo, mes, ano, shift_types_df):
    pdf = FPDF(orientation='L', unit='mm', format='A4')
    pdf.add_page(); pdf.set_font('Arial','B',16); pdf.set_text_color(0,45,98)
    pdf.cell(0,10,f"HOSPITAL HELP - ESCALA RADIOLOGIA - {mes.upper()} / {ano}",ln=True,align='C'); pdf.ln(2)
    headers = ['Seg','Ter','Qua','Qui','Sex','Sab','Dom']; label_w=25; day_w=(pdf.w-pdf.l_margin-pdf.r_margin-label_w)/7
    for i, week in enumerate(weeks):
        pdf.set_font('Arial','B',8); pdf.set_fill_color(0,45,98); pdf.set_text_color(255,255,255)
        pdf.cell(label_w,6,'Turno',1,0,'C',True)
        for idx, day in enumerate(week):
            pdf.cell(day_w,6,(f"{headers[idx]} {day:02d}" if day else headers[idx]),1,0,'C',True)
        pdf.ln()
        for turno in TURNOS:
            pdf.set_font('Arial','B',8); pdf.set_text_color(0,45,98); pdf.set_fill_color(240,240,240)
            pdf.cell(label_w,6,turno.replace('ã','a'),1,0,'C',True); pdf.set_font('Arial','',8); pdf.set_text_color(0,0,0)
            for day in week:
                nome = '-' if not day else str(pivot.at[turno, day] if day in pivot.columns else '')
                pdf.cell(day_w,6,nome[:20],1,0,'C')
            pdf.ln()
        pdf.ln(3)
    pdf.add_page(); pdf.set_font('Arial','B',14); pdf.set_text_color(0,45,98)
    pdf.cell(0,10,'FECHAMENTO FINANCEIRO - RH',ln=True); pdf.ln(3)
    widths=[90,25,25,25,30,40]; hdr=['Medico','Manha','Tarde','Noite','Plantoes','Total (R$)']
    pdf.set_font('Arial','B',9); pdf.set_fill_color(0,45,98); pdf.set_text_color(255,255,255)
    for w,h in zip(widths,hdr): pdf.cell(w,8,h,1,0,'C',True)
    pdf.ln(); pdf.set_font('Arial','',9); pdf.set_text_color(0,0,0); total_geral=0.0
    for _, r in resumo.iterrows():
        vals=[str(r['doctor_name'])[:36],str(int(r['Manhã'])),str(int(r['Tarde'])),str(int(r['Noite'])),str(int(r['Total_Plantões']))]
        for w,v in zip(widths[:-1],vals): pdf.cell(w,8,v,1,0,'L' if w==widths[0] else 'C')
        total=float(r['Total']); total_geral+=total; pdf.cell(widths[-1],8,f"{total:,.2f}".replace(',','X').replace('.',',').replace('X','.'),1,1,'R')
    pdf.set_font('Arial','B',9); pdf.cell(sum(widths[:-1]),8,'TOTAL GERAL',1,0,'R'); pdf.cell(widths[-1],8,f"{total_geral:,.2f}".replace(',','X').replace('.',',').replace('X','.'),1,1,'R')
    out=pdf.output(dest='S'); return out.encode('latin-1') if isinstance(out,str) else bytes(out)

# =================================================================
# VISUAL
# =================================================================
def aplicar_estilo_visual():
    st.markdown("""
    <style>
    @import url('https://fonts.googleapis.com/css2?family=Inter:wght@400;500;600;700;800&family=JetBrains+Mono:wght@400;500;600&display=swap');
    :root,.stApp{color-scheme:dark;--background-color:#0D1420!important;--secondary-background-color:#111A29!important;--text-color:#E6EAF2!important;--primary-color:#2563EB!important;color:#E6EAF2!important}
    html,body,.stApp,[data-testid="stAppViewContainer"],[data-testid="stMain"],[data-testid="stHeader"],.main{background:#0D1420!important}
    [data-testid="stHeader"]{background:transparent!important} html,body,[class*="css"]{font-family:'Inter',sans-serif}
    h1,h2,h3,h4,h5,h6{font-family:'Inter',sans-serif!important;color:#F4F6FA!important;font-weight:700!important}
    .stApp label,.stApp .stMarkdown,.stApp .stMarkdown p,.stApp [data-testid="stWidgetLabel"] p{color:#E6EAF2!important}
    .stApp [data-testid="stCaptionContainer"]{color:#A8B6CC!important}
    section[data-testid="stSidebar"]{background:#111A29!important;color:#E6EAF2!important;border-right:1px solid #1E2A3D}
    .stApp [data-baseweb="select"]>div,.stApp [data-baseweb="input"]>div,.stApp input,.stApp textarea{background:#0D1420!important;border:1px solid #26324A!important;color:#E6EAF2!important;border-radius:8px!important}
    .stButton button{border-radius:8px!important;font-weight:600!important}
    /* O tema salvo no navegador pode ser claro. Garanta pares de fundo/texto
       também nos controles e nos menus renderizados fora de .stApp. */
    :is(.stApp,[data-testid="stPopoverBody"],[data-testid="stDialog"]){color:#E6EAF2!important}
    :is(.stApp,[data-testid="stPopoverBody"],[data-testid="stDialog"]) :is(input,textarea){
        background:#0D1420!important;color:#E6EAF2!important;
        -webkit-text-fill-color:#E6EAF2!important;caret-color:#E6EAF2!important;
    }
    :is(.stApp,[data-testid="stPopoverBody"],[data-testid="stDialog"]) :is(input,textarea)::placeholder{
        color:#A8B6CC!important;-webkit-text-fill-color:#A8B6CC!important;opacity:1;
    }
    [data-baseweb="select"],[data-baseweb="select"] *{color:#E6EAF2!important}
    [data-baseweb="select"]>div{background:#0D1420!important;border-color:#475569!important}
    :is([data-testid="stSelectbox"],[data-testid="stMultiSelect"]) [role="group"]{
        background:#0D1420!important;color:#E6EAF2!important;border-color:#475569!important;
    }
    [data-baseweb="tag"]{background:#243C5D!important;color:#E6EAF2!important}
    [data-baseweb="popover"],[data-baseweb="menu"],[role="listbox"],
    [data-testid="stPopoverBody"],[data-testid="stDialog"] [role="dialog"]{
        background:#111A29!important;color:#E6EAF2!important;
    }
    [role="option"],[role="option"] *{background:#111A29!important;color:#E6EAF2!important}
    [role="option"]:hover,[role="option"][aria-selected="true"]{
        background:#243C5D!important;color:#FFFFFF!important;
    }
    [data-testid="stExpander"] summary,[data-testid="stExpander"] summary *,
    [data-testid="stPopoverBody"] :is(label,p,summary),
    [data-testid="stDialog"] :is(label,p,summary){color:#E6EAF2!important}
    [data-testid^="stBaseButton-"],[data-testid^="stBaseLinkButton-"],
    [data-testid="stPopoverButton"],a[data-testid="stLinkButton"]{
        background:#1E2A3D!important;color:#E6EAF2!important;border:1px solid #475569!important;
    }
    [data-testid^="stBaseButton-"] :is(p,span,svg){color:inherit!important}
    [data-testid^="stBaseButton-"]:hover{background:#243C5D!important;border-color:#93C5FD!important}
    [data-testid="stBaseButton-primary"], [data-testid="stBaseButton-primaryFormSubmit"]{
        background:#2563EB!important;color:#FFFFFF!important;border-color:#2563EB!important;
    }
    [data-testid^="stBaseButton-"]:disabled{
        background:#182232!important;color:#A8B6CC!important;border-color:#334155!important;opacity:1!important;
    }
    [data-testid="stFileUploaderDropzone"]{background:#111A29!important;border:1px dashed #64748B!important}
    [data-testid="stFileUploader"] :is(p,span,small){color:#E6EAF2!important}
    [data-testid="stExpander"] summary{background:#111A29!important}
    [data-testid="stAlert"],[data-testid="stAlertContainer"]{background:#1E2A3D!important;color:#E6EAF2!important}
    [data-testid="stAlert"] :is(p,li){color:#E6EAF2!important}
    [data-testid="stTable"] :is(th,td){background:#111A29!important;color:#E6EAF2!important;border-color:#475569!important}
    [data-testid="stMetricLabel"],[data-testid="stMetricLabel"] p{color:#E6EAF2!important}
    div[data-testid="stMetric"]{background:#111A29!important;border:1px solid #1E2A3D;border-radius:12px;padding:.9rem 1.1rem}
    div[data-testid="stMetricValue"]{font-family:'JetBrains Mono',monospace!important;color:#F4F6FA!important}
    div[data-testid="stExpander"],div[data-testid="stPopover"]{border:1px solid #1E2A3D!important;border-radius:12px!important;background:#111A29!important}
    .nav-eyebrow{font-size:.68rem;font-weight:700;letter-spacing:.09em;text-transform:uppercase;color:#A8B6CC!important;margin:1rem 0 .5rem .1rem}
    .sidebar-brand{display:flex;align-items:center;gap:12px;padding:6px 0 14px}.sidebar-brand .badge{background:linear-gradient(135deg,#2563EB,#1D4ED8);color:white;font-weight:800;width:44px;height:44px;border-radius:10px;display:flex;align-items:center;justify-content:center}.sidebar-brand .nome{font-weight:700}.sidebar-brand .depto{color:#7B8AA3;font-size:.78rem}
    .period-hero{text-align:center;padding:4px 0 6px}.period-hero .eyebrow{color:#64748B;font-size:.68rem;font-weight:800;letter-spacing:.12em;text-transform:uppercase}.period-hero .title{color:#F8FAFC;font-size:1.7rem;font-weight:800;letter-spacing:-.03em}
    .turno-legend{display:flex;gap:18px;margin:4px 0 14px;flex-wrap:wrap}.turno-legend .item{display:flex;align-items:center;gap:7px;font-size:.82rem;color:#AAB4C8}.turno-legend .dot{width:8px;height:8px;border-radius:50%}.dot-manha{background:#F59E0B}.dot-tarde{background:#06B6D4}.dot-noite{background:#8B5CF6}

    /* Identificação principal */
    .identity-panel-anchor{display:none}.identity-panel-head{display:flex;align-items:center;gap:12px;padding:5px 2px 10px}.identity-icon{width:44px;height:44px;display:flex;align-items:center;justify-content:center;border-radius:12px;background:linear-gradient(135deg,#2563EB,#1D4ED8);font-size:1.25rem}.identity-eyebrow{color:#93C5FD;font-size:.64rem;font-weight:900;letter-spacing:.10em}.identity-title{color:#F8FAFC;font-size:1.25rem;font-weight:800}.identity-subtitle{color:#A8B6CC;font-size:.78rem}
    div[data-testid="stVerticalBlockBorderWrapper"]:has(.identity-panel-anchor){border:1px solid #3B82F6!important;background:linear-gradient(135deg,rgba(37,99,235,.16),rgba(17,26,41,.98))!important;box-shadow:0 0 0 1px rgba(59,130,246,.10),0 8px 26px rgba(37,99,235,.12)!important;padding:.35rem .45rem .5rem!important;margin:.25rem 0 1rem!important}
    div[data-testid="stVerticalBlockBorderWrapper"]:has(.identity-panel-anchor) [data-baseweb="select"]>div{min-height:52px!important;border:2px solid #3B82F6!important;background:#0B1526!important;font-size:1rem!important}
    .personal-shift-count{display:flex;align-items:baseline;gap:8px;margin-top:8px;padding:8px 10px;border-radius:10px;background:rgba(37,99,235,.10);border:1px solid rgba(59,130,246,.22)}
    .personal-shift-count-number{font-family:'JetBrains Mono',monospace;color:#93C5FD;font-size:1.25rem;font-weight:800;line-height:1}
    .personal-shift-count-label{color:#D7E2F2;font-size:.82rem;font-weight:700}

    /* GRID UNIFORME DO CALENDÁRIO RÁPIDO — tamanho estrutural, não cosmético */
    [class*="st-key-calday_"] [data-testid="stVerticalBlockBorderWrapper"],
    [class*="st-key-calself_"] [data-testid="stVerticalBlockBorderWrapper"],
    [class*="st-key-calempty_"] [data-testid="stVerticalBlockBorderWrapper"],
    div[data-testid="stVerticalBlockBorderWrapper"]:has(.quick-day-title){
        height:230px!important;min-height:230px!important;max-height:230px!important;
        box-sizing:border-box!important;
        background:#111A29!important;
        border:1px solid #334155!important;
        border-radius:11px!important;
        overflow:hidden!important;
    }
    /* Fallback + regra direta: o DIA INTEIRO muda de tom quando há Você. */
    [class*="st-key-calself_"] [data-testid="stVerticalBlockBorderWrapper"],
    [class*="st-key-calself_"],
    div[data-testid="stVerticalBlockBorderWrapper"]:has(.quick-day-title.day-has-self){
        background:linear-gradient(180deg,rgba(37,99,235,.24),rgba(15,23,38,.98))!important;
        border-color:#3B82F6!important;
        box-shadow:0 0 0 1px rgba(59,130,246,.18) inset,0 7px 18px rgba(37,99,235,.10)!important;
    }
    /* O bloco interno sempre começa no topo e usa o MESMO gap entre data/turnos. */
    [class*="st-key-calday_"] [data-testid="stVerticalBlock"],
    [class*="st-key-calself_"] [data-testid="stVerticalBlock"],
    [class*="st-key-calempty_"] [data-testid="stVerticalBlock"],
    div[data-testid="stVerticalBlockBorderWrapper"]:has(.quick-day-title) [data-testid="stVerticalBlock"]{
        gap:8px!important;
        justify-content:flex-start!important;
        align-content:flex-start!important;
        padding:0!important;
    }
    /* Data: altura invariável e sempre ancorada no topo. */
    .quick-day-title{
        height:28px!important;min-height:28px!important;max-height:28px!important;
        display:flex!important;align-items:center!important;
        margin:0!important;padding:0!important;
        color:#F8FAFC;font-size:1rem;font-weight:800;line-height:1!important;
        overflow:hidden!important;white-space:nowrap!important;
    }
    div[data-testid="stVerticalBlockBorderWrapper"]:has(.quick-day-title) [data-testid="stMarkdownContainer"] p{margin:0!important;}
    /* Cada um dos 3 turnos ocupa exatamente 40px. O gap vem do pai (8px). */
    [class*="st-key-calday_"] .stButton,
    [class*="st-key-calday_"] .stPopover,
    [class*="st-key-calself_"] .stButton,
    [class*="st-key-calself_"] .stPopover,
    div[data-testid="stVerticalBlockBorderWrapper"]:has(.quick-day-title) .stButton,
    div[data-testid="stVerticalBlockBorderWrapper"]:has(.quick-day-title) .stPopover{
        height:40px!important;min-height:40px!important;max-height:40px!important;
        margin:0!important;padding:0!important;
    }
    [class*="st-key-calday_"] button,
    [class*="st-key-calself_"] button,
    div[data-testid="stVerticalBlockBorderWrapper"]:has(.quick-day-title) button{
        width:100%!important;
        height:40px!important;min-height:40px!important;max-height:40px!important;
        margin:0!important;padding:.2rem .48rem!important;
        border-radius:10px!important;
    }
    [class*="st-key-calday_"] button p,
    [class*="st-key-calself_"] button p,
    div[data-testid="stVerticalBlockBorderWrapper"]:has(.quick-day-title) button p{
        margin:0!important;line-height:1!important;
        white-space:nowrap!important;overflow:hidden!important;text-overflow:ellipsis!important;
        font-size:.79rem!important;
    }
    /* Você tem o mesmo 40px dos demais slots e nenhum conteúdo extra. */
    div[data-testid="stMarkdownContainer"]:has(.quick-self-slot){
        height:40px!important;min-height:40px!important;max-height:40px!important;
        margin:0!important;padding:0!important;
    }
    .quick-self-slot{
        display:flex;align-items:center;gap:7px;width:100%;box-sizing:border-box;
        height:40px!important;min-height:40px!important;max-height:40px!important;
        margin:0!important;padding:5px 10px;border-radius:10px;
        background:linear-gradient(135deg,rgba(37,99,235,.34),rgba(29,78,216,.20));
        border:1px solid #3B82F6;border-left:3px solid #60A5FA;
        box-shadow:0 0 0 1px rgba(59,130,246,.08) inset;
        overflow:hidden;
    }
    .quick-self-slot .self-emoji{flex:0 0 auto}
    .quick-self-slot .self-check{display:inline-flex;align-items:center;justify-content:center;width:18px;height:18px;border-radius:50%;background:#3B82F6;color:#FFF;font-size:.72rem;font-weight:900;flex:0 0 18px}
    .quick-self-slot .self-label{color:#F8FBFF;font-weight:800;font-size:.88rem;white-space:nowrap}
    .quick-day-spacer{height:40px!important;min-height:40px!important;max-height:40px!important;margin:0!important;padding:0!important;}
    .personal-shift-total{display:flex;align-items:center;justify-content:space-between;gap:12px;padding:.65rem .8rem;border-radius:10px;background:rgba(37,99,235,.10);border:1px solid rgba(59,130,246,.28);color:#A8B6CC;font-size:.86rem}
    .personal-shift-total strong{color:#F8FAFC;font-size:1rem;font-weight:800;white-space:nowrap}
    .month-summary{color:#7B8AA3;font-size:.82rem;margin:.15rem 0 .6rem}
    .block-container{padding-top:.8rem!important}
    @media(max-width:700px){.block-container{padding-left:.65rem!important;padding-right:.65rem!important}.period-hero .title{font-size:1.45rem}}

    .help-calendar {display:grid;grid-template-columns:repeat(7,minmax(0,1fr));gap:.5rem}
    .help-day {background:#111A29;border:1px solid #26354a;border-radius:14px;padding:.7rem;min-width:0}
    .help-day.today {border-color:#60a5fa}
    .help-day header {display:flex;align-items:baseline;gap:.4rem;flex-wrap:wrap;margin-bottom:.6rem}
    .help-day time {color:#f4f6fa;font:650 1.35rem/1.1 Inter,sans-serif;letter-spacing:-.04em}
    .help-day small {color:#a8b6cc;font-size:.73rem}
    .help-shift {border-left:2px solid var(--turn-color);padding-left:.45rem;margin-top:.55rem;overflow-wrap:anywhere;color:#e6eaf2;font-size:1.125rem;font-weight:600;line-height:1.3}
    .help-shift small {display:block;font-weight:400}
    .help-shift.morning {--turn-color:#f59e0b}.help-shift.afternoon {--turn-color:#06b6d4}.help-shift.night {--turn-color:#8b5cf6}
    .period-hero .title {font-size:clamp(1.5rem,3vw,2.6rem);font-weight:650;letter-spacing:-.055em}
    .period-hero .eyebrow,.sidebar-brand .depto {color:#a8b6cc}
    .sidebar-brand .nome {font-size:1.12rem;letter-spacing:-.035em}
    section[data-testid="stSidebar"] .stButton button {justify-content:flex-start;padding:.58rem .8rem}
    section[data-testid="stSidebar"] .stButton button[kind="secondary"] {background:transparent!important;border-color:transparent!important}
    section[data-testid="stSidebar"] .stButton button[kind="secondary"]:hover {background:#1e2a3d!important}
    section[data-testid="stSidebar"] .stButton button[kind="primary"] {background:#192e50!important;border-color:#34557d!important;box-shadow:inset 3px 0 #60a5fa}
    [data-testid="stMetric"],[data-testid="stForm"] {background:#111a29;border:1px solid #2b394e;border-radius:14px;padding:1rem}
    [data-testid="stMetricValue"] {font-variant-numeric:tabular-nums;letter-spacing:-.045em}
    [data-testid="stExpander"] details {border-radius:14px;overflow:hidden;border-color:#2b394e}
    .stApp button:focus-visible,.stApp summary:focus-visible {outline:3px solid #93c5fd;outline-offset:2px}
    @media(min-width:701px){[data-testid="stMainBlockContainer"]{max-width:100rem;margin-inline:auto;padding-inline:clamp(1rem,3vw,3.5rem)}}
    @media(max-width:900px){.help-calendar{grid-template-columns:repeat(3,minmax(0,1fr))}.help-calendar .offset{display:none}}
    @media(max-width:570px){.help-calendar{grid-template-columns:1fr}.help-day{display:grid;grid-template-columns:repeat(3,minmax(0,1fr));gap:.45rem}.help-day header{grid-column:1/-1;margin:0}.help-shift{margin:0}}
    </style>
    """, unsafe_allow_html=True)


aplicar_estilo_visual()

# =================================================================
# LOGIN E PERFIS
# =================================================================
ROLES = {'medico': 'Médico', 'secretaria': 'Secretária', 'coordenadora': 'Coordenadora', 'master': 'Master'}
SCALE = '📅 Escala'
SWAPS = '🔄 Trocas'
TRACKER = '⏱️ Tracker de exames'
ACCESS = '🔐 Gestão de acessos'
ADMIN_PAGES = ['🔁 Padrão Rotativo', '👥 Equipe', '💰 Fechamento RH', '⚙️ Turnos e Valores', '💾 Backup']


def password_digest(password, salt):
    return hashlib.pbkdf2_hmac('sha256', password.encode(), bytes.fromhex(salt), 600000).hex()


def account(login):
    rows = fetch_data('SELECT role, verifier FROM help_private.accounts WHERE login=%s AND active', (login,))
    return None if rows.empty else rows.iloc[0]


def authenticate(login, password):
    def check(conn):
        with conn.cursor() as cur:
            cur.execute("""SELECT verifier FROM help_private.accounts WHERE login=%s AND active
                           AND (blocked_until IS NULL OR blocked_until <= now()) FOR UPDATE""", (login,))
            row = cur.fetchone()
            if row is None:
                return None
            salt, expected = row[0].split(':')
            if hmac.compare_digest(password_digest(password, salt), expected):
                cur.execute('UPDATE help_private.accounts SET failures=0, blocked_until=NULL WHERE login=%s', (login,))
                return row[0]
            cur.execute("""UPDATE help_private.accounts SET
                        blocked_until=CASE WHEN failures>=4 THEN now()+interval '5 minutes' END,
                        failures=CASE WHEN failures>=4 THEN 0 ELSE failures+1 END WHERE login=%s""", (login,))
            return None
    return _with_connection(check, transactional=True)


def logout():
    st.session_state.clear()


login = st.session_state.get('signed_in_as')
record = account(login) if login else None
if record is None or record.verifier != st.session_state.get('credential_version'):
    if login:
        logout()
    with st.columns([1,1.2,1])[1]:
        with st.form('login', clear_on_submit=True):
            st.markdown("<div class='sidebar-brand'><div class='badge'>HH</div><div><div class='nome'>Hospital HELP</div><div class='depto'>Radiologia</div></div></div>", unsafe_allow_html=True)
            username = st.text_input('Usuário', value='medico')
            password = st.text_input('Senha', type='password')
            if st.form_submit_button('Entrar', type='primary', use_container_width=True):
                username = username.strip().lower()
                verified = authenticate(username, password)
                if verified:
                    st.session_state['signed_in_as'] = username
                    st.session_state['credential_version'] = verified
                    st.rerun()
                st.error('Acesso recusado. Após cinco tentativas incorretas, aguarde cinco minutos.')
    st.stop()

role = record.role
master = role == 'master'
can_edit_scale = role in ('medico', 'master')
allowed_pages = [SCALE]
if can_edit_scale:
    allowed_pages.append(SWAPS)
if role in ('secretaria', 'coordenadora', 'master'):
    allowed_pages.append(TRACKER)
if role in ('coordenadora', 'master'):
    allowed_pages.extend(ADMIN_PAGES)
if master:
    allowed_pages.append(ACCESS)

# =================================================================
try:
    df_docs = fetch_doctors()
except psycopg2.Error as e:
    st.error("☁️ A conexão com o Supabase caiu e ainda não conseguiu se restabelecer.")
    st.caption("Isso pode acontecer logo após o projeto acordar/reiniciar. Nenhum dado foi apagado.")
    with st.expander("Detalhes técnicos"):
        st.code(str(e))
    if st.button("🔄 Reconectar agora", type="primary", use_container_width=True, key="retry_fetch_doctors"):
        fetch_doctors.clear()
        st.cache_data.clear()
        st.rerun()
    st.stop()

if not df_docs.empty:
    df_docs['ativo'] = df_docs['ativo'].fillna(False).astype(bool)
active_names = df_docs[df_docs['ativo']]['name'].tolist() if not df_docs.empty else []
all_names = df_docs['name'].tolist() if not df_docs.empty else []
id_by_name = {r['name']: int(r['id']) for _,r in df_docs.iterrows()} if not df_docs.empty else {}
name_by_id = {int(r['id']): r['name'] for _,r in df_docs.iterrows()} if not df_docs.empty else {}

hoje = datetime.date.today()
st.session_state.setdefault('period_month', hoje.month)
st.session_state.setdefault('period_year', hoje.year)
st.session_state.setdefault('page', '📅 Escala')
st.session_state.setdefault('scale_edit_mode', False)
st.session_state.setdefault('show_pattern_preview', False)



def _set_page(label): st.session_state['page'] = label

def _period_changed():
    st.session_state['show_pattern_preview'] = False
    st.session_state['scale_edit_mode'] = False
    st.session_state.pop('rh_pdf', None)
    st.session_state.pop('rh_pdf_key', None)

def _shift_period(delta):
    mes=int(st.session_state['period_month'])+delta; ano=int(st.session_state['period_year'])
    if mes<1: mes,ano=12,ano-1
    if mes>12: mes,ano=1,ano+1
    st.session_state['period_month']=mes; st.session_state['period_year']=ano; _period_changed()

def _ir_para_hoje():
    st.session_state['period_month']=hoje.month; st.session_state['period_year']=hoje.year; _period_changed()

def _toggle_scale_edit(): st.session_state['scale_edit_mode']=not st.session_state['scale_edit_mode']

def _toggle_pattern_preview(): st.session_state['show_pattern_preview']=not st.session_state['show_pattern_preview']


def render_period_selector():
    mes=int(st.session_state['period_month']); ano=int(st.session_state['period_year'])
    p1,p2,p3=st.columns([1.15,4.7,1.15])
    p1.button('‹',use_container_width=True,on_click=_shift_period,args=(-1,),key=f'prev_{st.session_state["page"]}')
    p2.markdown(f"<div class='period-hero'><div class='eyebrow'>Escala</div><div class='title'>{MESES[mes-1]} {ano}</div></div>",unsafe_allow_html=True)
    p3.button('›',use_container_width=True,on_click=_shift_period,args=(1,),key=f'next_{st.session_state["page"]}')
    a,b,c,d=st.columns([2.3,1.1,1.5,2.3])
    b.button('Hoje',use_container_width=True,on_click=_ir_para_hoje,key=f'today_{st.session_state["page"]}')
    with c.popover('📅 Outro mês',use_container_width=True):
        years=list(range(hoje.year-3,hoje.year+5));
        if ano not in years: years=sorted(set(years+[ano]))
        st.selectbox('Mês',range(1,13),format_func=lambda x:MESES[x-1],key='period_month',on_change=_period_changed)
        st.selectbox('Ano',years,key='period_year',on_change=_period_changed)


def nav_button(label,key):
    st.sidebar.button(label.split(' ', 1)[-1],key=key,type='primary' if st.session_state['page']==label else 'secondary',use_container_width=True,on_click=_set_page,args=(label,))

with st.sidebar:
    st.markdown("<div class='sidebar-brand'><div class='badge'>HH</div><div><div class='nome'>Hospital HELP</div><div class='depto'>Radiologia</div></div></div>",unsafe_allow_html=True)
    st.divider()

for label in allowed_pages:
    nav_button(label, 'nav_' + label)
st.sidebar.caption(f'{login} · {ROLES[role]}')
st.sidebar.button('Sair', on_click=logout)
if st.session_state.get('page') not in allowed_pages:
    st.session_state['page'] = SCALE

page=st.session_state['page']; mes_num=int(st.session_state['period_month']); ano=int(st.session_state['period_year']); mes_nome=MESES[mes_num-1]

# =================================================================
# CALENDÁRIO OPERACIONAL UNIFORME
# =================================================================
def fixed_day_container(key):
    """Altura fixa real; mantém fallback para versões antigas do Streamlit."""
    try:
        return st.container(height=230, border=True, key=key)
    except TypeError:
        try:
            return st.container(height=230, border=True)
        except TypeError:
            return st.container(border=True)


def render_repassar_plantao(shift_date, shift_time, owner_id, owner_name, viewer_id):
    key = f"repassar_{shift_date.isoformat()}_{shift_time}_{viewer_id}_{owner_id}_{owner_name}"
    if st.button('Repassar plantão', key=f'{key}_abrir', use_container_width=True):
        st.session_state[f'{key}_aberto'] = not st.session_state.get(f'{key}_aberto', False)
    if st.session_state.get(f'{key}_aberto', False):
        docs = fetch_doctors()
        candidatos = {
            int(r['id']): str(r['name']) for _, r in docs.iterrows()
            if bool(r['ativo']) and (
                int(r['id']) != owner_id if owner_id is not None else str(r['name']) != owner_name
            )
        }
        if not candidatos:
            st.info('Não há outros médicos ativos para receber este plantão.')
            return
        escolhido = st.selectbox(
            'Médico que receberá o plantão', [None] + list(candidatos),
            format_func=lambda x: 'Selecione um médico' if x is None else candidatos[x],
            key=f'{key}_medico',
        )
        if escolhido is not None:
            st.caption(f"{shift_date:%d/%m/%Y} · {shift_time}: {owner_name} → {candidatos[escolhido]}")
        if st.button('Confirmar repasse', key=f'{key}_confirmar',
                     disabled=escolhido is None, use_container_width=True):
            ok, nome = replace_occupied_shift_atomic(
                shift_date, shift_time, owner_id, owner_name,
                escolhido, candidatos[escolhido], require_active=True,
            )
            if ok:
                st.cache_data.clear()
                st.session_state.pop('rh_pdf', None)
                st.session_state.pop('rh_pdf_key', None)
                st.session_state.pop('backup', None)
            st.session_state['claim_flash'] = (
                'success' if ok else 'warning',
                f"Plantão de {shift_date:%d/%m/%Y} · {shift_time} repassado para {nome}."
                if ok else f"Repasse não realizado. O plantão ou o cadastro mudou: {nome}",
            )
            st.rerun()


def render_quick_claim_calendar(df_raw, ano, mes, doctor_name, doctor_id):
    calendar.setfirstweekday(calendar.MONDAY)
    weeks=calendar.monthcalendar(ano,mes)
    occupied={}
    if not df_raw.empty:
        for _,r in df_raw.iterrows():
            dt=pd.Timestamp(r['shift_date']).date(); occupied[(dt,r['shift_time'])]={'name':str(r['doctor_name']),'id':None if pd.isna(r.get('doctor_id')) else int(r['doctor_id'])}
    meus=[]
    if not df_raw.empty:
        for _,r in df_raw[df_raw['doctor_name']==doctor_name].sort_values(['shift_date','shift_time']).iterrows():
            meus.append((pd.Timestamp(r['shift_date']).date(),str(r['shift_time'])))
    emoji={'Manhã':'🌅','Tarde':'☀️','Noite':'🌙'}
    st.caption("Toque em **+ Assumir** nas vagas. Toque em um **plantão ocupado** para ver as ações, incluindo **Repassar plantão**.")
    for week_idx,week in enumerate(weeks):
        cols=st.columns(7,gap='small')
        for wd,day in enumerate(week):
            with cols[wd]:
                if day==0:
                    day_box = fixed_day_container(f"calempty_{ano}_{mes}_{week_idx}_{wd}")
                    with day_box:
                        st.markdown("<div class='quick-day-title'>&nbsp;</div>",unsafe_allow_html=True)
                        st.markdown("<div class='quick-day-spacer'></div>",unsafe_allow_html=True)
                        st.markdown("<div class='quick-day-spacer'></div>",unsafe_allow_html=True)
                        st.markdown("<div class='quick-day-spacer'></div>",unsafe_allow_html=True)
                    continue

                dt=datetime.date(ano,mes,day)
                day_has_self=any(occupied.get((dt,t),{}).get('name')==doctor_name for t in TURNOS)
                day_key = f"calself_{ano}_{mes}_{day}" if day_has_self else f"calday_{ano}_{mes}_{day}"
                with fixed_day_container(day_key):
                    hoje_txt=' · Hoje' if dt==hoje else ''
                    self_cls=' day-has-self' if day_has_self else ''
                    st.markdown(f"<div class='quick-day-title{self_cls}'>{DIAS_SEMANA_CURTO[wd]} {day:02d}{hoje_txt}</div>",unsafe_allow_html=True)
                    for turno in TURNOS:
                        info=occupied.get((dt,turno)); em=emoji[turno]
                        if info:
                            atual=info['name']; atual_id=info['id']
                            label = f"{em} ✓ Você" if atual==doctor_name else f"{em} {atual}"
                            with st.popover(label, use_container_width=True):
                                st.caption(f"{turno} · {day:02d}/{mes:02d} · atualmente com **{atual}**")
                                if st.button('✋ Assumir este plantão',key=f'take_{ano}_{mes}_{day}_{turno}_{doctor_id}',type='primary',use_container_width=True,disabled=atual==doctor_name):
                                    ok,owner=replace_occupied_shift_atomic(dt,turno,atual_id,atual,doctor_id,doctor_name)
                                    st.session_state['claim_flash']=('success' if ok else 'warning', f"Você assumiu {turno.lower()} de {day:02d}/{mes:02d}." if ok else f"Não foi possível: o plantão agora está com {owner}.")
                                    st.rerun()
                                opcoes=[x for x in meus if x!=(dt,turno)]
                                swap_key=f'swap_menu_{ano}_{mes}_{day}_{turno}_{doctor_id}_{atual_id}'
                                if st.button('🔄 Trocar plantão',key=f'{swap_key}_abrir',use_container_width=True,disabled=not opcoes):
                                    st.session_state[swap_key]=not st.session_state.get(swap_key,False)
                                if opcoes and st.session_state.get(swap_key,False):
                                    pick=st.selectbox('Trocar com um plantão meu',opcoes,format_func=lambda x:f"{x[0].strftime('%d/%m')} · {x[1]}",key=f'swap_pick_{ano}_{mes}_{day}_{turno}_{doctor_id}')
                                    if st.button('🔄 Confirmar troca',key=f'swap_inline_{ano}_{mes}_{day}_{turno}_{doctor_id}',use_container_width=True):
                                        ok,msg=swap_with_my_shift_atomic(dt,turno,atual_id,pick[0],pick[1],doctor_id)
                                        st.session_state['claim_flash']=('success' if ok else 'warning',msg); st.rerun()
                                render_repassar_plantao(dt, turno, atual_id, atual, doctor_id)
                        else:
                            if st.button(f"＋ {turno}",key=f'claim_{ano}_{mes}_{day}_{turno}_{doctor_id}',use_container_width=True):
                                ok,owner=claim_shift_atomic(dt,turno,doctor_id,doctor_name)
                                st.session_state['claim_flash']=('success' if ok else 'warning',f"{turno} de {day:02d}/{mes:02d} assumido." if ok else f"Esse turno acabou de ser assumido por {owner}.")
                                st.rerun()


def render_readonly_calendar(pivot, ano, mes):
    first_weekday, days = calendar.monthrange(ano, mes)
    cards = ["<div class='offset' aria-hidden='true'></div>"] * first_weekday
    shift_styles = dict(zip(TURNOS, ('morning', 'afternoon', 'night')))
    for day in range(1, days + 1):
        date = datetime.date(ano, mes, day)
        weekday = DIAS_SEMANA_CURTO[date.weekday()]
        is_today = date == hoje
        slots = []
        for turno in TURNOS:
            value = pivot.at[turno, day] if day in pivot.columns else None
            name = str(value).strip() if pd.notna(value) else ''
            slots.append(f"<div class='help-shift {shift_styles[turno]}'><small>{turno}</small>{html.escape(name) or '—'}</div>")
        cards.append(
            f"<article class='help-day{' today' if is_today else ''}'><header>"
            f"<time datetime='{date.isoformat()}'>{day:02d}</time><small>{weekday}{' · Hoje' if is_today else ''}</small>"
            f"</header>{''.join(slots)}</article>"
        )
    st.markdown("<div class='help-calendar'>" + ''.join(cards) + "</div>", unsafe_allow_html=True)

# =================================================================
# PÁGINAS
# =================================================================
if page=='📅 Escala':
    render_period_selector(); mes_num=int(st.session_state['period_month']); ano=int(st.session_state['period_year']); mes_nome=MESES[mes_num-1]
    df_raw=fetch_month_schedule(ano,mes_num); pivot=schedule_to_pivot(df_raw,ano,mes_num); total=calendar.monthrange(ano,mes_num)[1]*3; filled=len(df_raw)
    if not can_edit_scale:
        render_readonly_calendar(pivot, ano, mes_num)
        st.stop()
    if st.session_state.get('medico_alvo_escala') not in ['']+active_names: st.session_state.pop('medico_alvo_escala',None)
    with st.container(border=True):
        st.markdown("<span class='identity-panel-anchor'></span>",unsafe_allow_html=True)
        st.markdown("<div class='identity-panel-head'><div class='identity-icon'>👤</div><div><div class='identity-eyebrow'>IDENTIFIQUE-SE PARA USAR A ESCALA</div><div class='identity-title'>Eu sou...</div><div class='identity-subtitle'>Escolha seu nome uma vez. Depois é só tocar no plantão que deseja assumir.</div></div></div>",unsafe_allow_html=True)
        medico=st.selectbox('Selecione seu nome',['']+active_names,key='medico_alvo_escala',label_visibility='collapsed',placeholder='Toque aqui e escolha seu nome')
    flash=st.session_state.pop('claim_flash',None)
    if flash: getattr(st,flash[0])(flash[1])
    st.markdown("<div class='turno-legend'><div class='item'><span class='dot dot-manha'></span>Manhã</div><div class='item'><span class='dot dot-tarde'></span>Tarde</div><div class='item'><span class='dot dot-noite'></span>Noite</div></div>",unsafe_allow_html=True)
    if medico:
        render_quick_claim_calendar(df_raw,ano,mes_num,medico,id_by_name[medico])
    else:
        st.info("Escolha seu nome em **Eu sou** para assumir um turno vazio com um toque."); render_readonly_calendar(pivot,ano,mes_num)

    # Resumo pessoal: lista detalhada + quantidade e valor total no mês.
    if medico:
        df_pessoal = df_raw[df_raw['doctor_name'] == medico].copy().sort_values(['shift_date','shift_time'])
        qtd_plantao = int(len(df_pessoal))
        rotulo_qtd = f"{qtd_plantao} plantão" if qtd_plantao == 1 else f"{qtd_plantao} plantões"

        with st.expander(f"📅 Meus plantões · {rotulo_qtd} neste mês"):
            shift_types_df_ics = get_shift_types()
            valor_por_turno = {
                str(r['name']): float(r['value'] or 0)
                for _, r in shift_types_df_ics.iterrows()
            } if not shift_types_df_ics.empty else {}

            if df_pessoal.empty:
                valor_total_mes = 0.0
                st.caption(f"Nenhum plantão de {medico} em {mes_nome}/{ano}.")
            else:
                lista_pessoal = df_pessoal.copy()
                lista_pessoal['Data'] = pd.to_datetime(lista_pessoal['shift_date']).dt.strftime('%d/%m/%Y')
                lista_pessoal['Dia'] = pd.to_datetime(lista_pessoal['shift_date']).dt.weekday.map(lambda x: DIAS_SEMANA_CURTO[int(x)])
                lista_pessoal = lista_pessoal.rename(columns={'shift_time':'Turno'})
                lista_pessoal['Valor_num'] = lista_pessoal['Turno'].map(valor_por_turno).fillna(0.0).astype(float)
                valor_total_mes = float(lista_pessoal['Valor_num'].sum())
                lista_pessoal['Valor'] = lista_pessoal['Valor_num'].map(
                    lambda v: f"R$ {v:,.2f}".replace(',', 'X').replace('.', ',').replace('X', '.')
                )
                st.dataframe(
                    lista_pessoal[['Dia','Data','Turno','Valor']],
                    hide_index=True,
                    use_container_width=True,
                )

                ics_bytes = generate_ics(df_pessoal, medico, shift_types_df_ics)
                st.download_button(
                    "📅 Adicionar meus plantões ao calendário (.ics)",
                    data=ics_bytes,
                    file_name=f"Plantões_{medico}_{mes_nome}_{ano}.ics",
                    mime="text/calendar",
                    use_container_width=True,
                    key=f"ics_{ano}_{mes_num}_{id_by_name[medico]}",
                )

            valor_total_fmt = f"R$ {valor_total_mes:,.2f}".replace(',', 'X').replace('.', ',').replace('X', '.')
            st.divider()
            t1, t2 = st.columns(2)
            t1.metric("Total de plantões no mês", rotulo_qtd)
            t2.metric("Valor total no mês", valor_total_fmt)

    cobertura=filled/total*100 if total else 0; st.markdown(f"<div class='month-summary'>{filled}/{total} turnos cobertos · {max(total-filled,0)} sem médico · {cobertura:.0f}% de cobertura</div>",unsafe_allow_html=True)
    if master:
        with st.expander('⚙️ Administração e ferramentas'):
            a,b=st.columns(2)
            a.button('✨ Aplicar Padrão Rotativo',use_container_width=True,on_click=_toggle_pattern_preview)
            b.button('✏️ Editar escala completa',use_container_width=True,on_click=_toggle_scale_edit)
    # Proteção no servidor/session_state: não basta esconder os botões.
    if not master:
        st.session_state['show_pattern_preview'] = False
        st.session_state['scale_edit_mode'] = False

    if master and st.session_state['show_pattern_preview']:
        fix=fetch_fixed_pattern(); desired=build_pattern_assignments(ano,mes_num,fix)
        st.subheader('Prévia do padrão rotativo')
        st.caption('O ciclo reinicia em **Semana 1 no começo de cada mês**. Semanas 5 e 6 repetem Semana 1 e Semana 2.')
        resumo_semana = rotation_month_summary(ano, mes_num)
        st.markdown(' · '.join([f"Linha {linha}: **Semana {semana}** ({inicio:02d}–{fim:02d})" for linha,semana,inicio,fim in resumo_semana]))
        current_map={(pd.Timestamp(r['shift_date']).date(),r['shift_time']):r['doctor_name'] for _,r in df_raw.iterrows()}
        desired_map={(r[0],r[1]):r[3] for r in desired}
        keys=set(current_map)|set(desired_map)
        mantidos=sum(1 for k in keys if current_map.get(k) and current_map.get(k)==desired_map.get(k))
        alterados=sum(1 for k in keys if current_map.get(k) and desired_map.get(k) and current_map.get(k)!=desired_map.get(k))
        novos=sum(1 for k in keys if not current_map.get(k) and desired_map.get(k))
        vazios=sum(1 for k in keys if current_map.get(k) and not desired_map.get(k))
        p1,p2,p3,p4=st.columns(4); p1.metric('Mantidos',mantidos); p2.metric('Alterados',alterados); p3.metric('Novos',novos); p4.metric('Ficarão vazios',vazios)
        if alterados or vazios: st.warning('Edições manuais divergentes do padrão serão substituídas.')
        if st.checkbox('Estou ciente. Substituir a escala deste mês pelo padrão.') and st.button('Aplicar padrão ao mês',type='primary'):
            ini,fim=month_bounds(ano,mes_num); execute_transacional([('DELETE FROM shift_schedule WHERE shift_date >= %s AND shift_date < %s',(ini,fim)),('INSERT INTO shift_schedule(shift_date,shift_time,doctor_id,doctor_name) VALUES %s',desired)]); st.session_state['show_pattern_preview']=False; st.rerun()
    if master and st.session_state['scale_edit_mode']:
        st.subheader('✏️ Edição administrativa da escala'); calendar.setfirstweekday(calendar.MONDAY); weeks=calendar.monthcalendar(ano,mes_num); existing=df_raw['doctor_name'].dropna().tolist() if not df_raw.empty else []; opts=['']+sorted(set(active_names+existing)); edits=[]
        for i,week in enumerate(weeks):
            data={f'w{i}_d{idx}':(['','',''] if day==0 else [pivot.at[t,day] for t in TURNOS]) for idx,day in enumerate(week)}; dfw=pd.DataFrame(data,index=TURNOS).reset_index().rename(columns={'index':'Turno'}); conf={'Turno':st.column_config.TextColumn('Turno',disabled=True)}
            for idx,day in enumerate(week): conf[f'w{i}_d{idx}']=st.column_config.TextColumn(DIAS_SEMANA_CURTO[idx],disabled=True) if day==0 else st.column_config.SelectboxColumn(f'{DIAS_SEMANA_CURTO[idx]} {day:02d}',options=opts)
            ed=st.data_editor(dfw,column_config=conf,hide_index=True,use_container_width=True,key=f'edit_{i}_{ano}_{mes_num}'); edits.append((week,ed))
        if st.button('💾 Salvar escala deste mês',type='primary'):
            rows=[]
            for dt,t,n in current_state_from_edits(edits,ano,mes_num): rows.append((dt,t,id_by_name[n],n))
            ini,fim=month_bounds(ano,mes_num); execute_transacional([('DELETE FROM shift_schedule WHERE shift_date >= %s AND shift_date < %s',(ini,fim)),('INSERT INTO shift_schedule(shift_date,shift_time,doctor_id,doctor_name) VALUES %s',rows)]); st.session_state['scale_edit_mode']=False; st.rerun()

elif page=='🔄 Trocas' and can_edit_scale:
    render_period_selector(); mes_num=int(st.session_state['period_month']); ano=int(st.session_state['period_year']); st.header('🔄 Trocas de plantão')
    df=fetch_month_schedule(ano,mes_num)
    if df.empty: st.info('Não há plantões neste mês.')
    else:
        df=df.reset_index(drop=True); labels={i:f"{pd.Timestamp(r['shift_date']).strftime('%d/%m')} · {r['shift_time']} · {r['doctor_name']}" for i,r in df.iterrows()}; t1,t2=st.tabs(['Trocar dois plantões','Substituir médico'])
        with t1:
            a=st.selectbox('Plantão A',list(labels),format_func=lambda x:labels[x]); opts=[x for x in labels if x!=a]; b=st.selectbox('Plantão B',opts,format_func=lambda x:labels[x]) if opts else None
            if b is not None and st.button('🔄 Confirmar troca',type='primary'):
                ra,rb=df.loc[a],df.loc[b]; execute_transacional([('UPDATE shift_schedule SET doctor_id=%s,doctor_name=%s WHERE shift_date=%s AND shift_time=%s',(int(rb['doctor_id']),rb['doctor_name'],ra['shift_date'],ra['shift_time'])),('UPDATE shift_schedule SET doctor_id=%s,doctor_name=%s WHERE shift_date=%s AND shift_time=%s',(int(ra['doctor_id']),ra['doctor_name'],rb['shift_date'],rb['shift_time']))]); st.rerun()
        with t2:
            idx=st.selectbox('Plantão',list(labels),format_func=lambda x:labels[x]); atual=df.loc[idx]; candidatos=[n for n in active_names if n!=atual['doctor_name']]; novo=st.selectbox('Novo médico',candidatos) if candidatos else None
            if novo and st.button('Substituir médico',type='primary'): execute_query('UPDATE shift_schedule SET doctor_id=%s,doctor_name=%s WHERE shift_date=%s AND shift_time=%s',(id_by_name[novo],novo,atual['shift_date'],atual['shift_time'])); st.rerun()

elif page=='🔁 Padrão Rotativo':
    st.header('🔁 Padrão Rotativo')
    st.info('A rotação **reinicia todo mês**: a primeira linha do calendário é sempre Semana 1, depois Semana 2, 3 e 4. Se houver uma quinta ou sexta linha, ela repete Semana 1 e Semana 2.')
    st.caption(f'Exemplo em {MESES[int(st.session_state["period_month"])-1]} {int(st.session_state["period_year"])}:')
    exemplo = rotation_month_summary(int(st.session_state['period_year']), int(st.session_state['period_month']))
    st.markdown(' · '.join([f"Linha {linha}: **Semana {semana}** ({inicio:02d}–{fim:02d})" for linha,semana,inicio,fim in exemplo]))
    raw=fetch_fixed_pattern(); pattern_opts=['']+sorted(set(active_names+(raw['doctor_name'].dropna().tolist() if not raw.empty else []))); edits=[]
    for w in range(4):
        st.markdown(f"#### Semana {w+1}")
        part=raw[raw['week_num']==w] if not raw.empty else pd.DataFrame(); piv=part.pivot(index='shift_time',columns='weekday',values='doctor_name').reindex(TURNOS).reindex(columns=range(7)).fillna('') if not part.empty else pd.DataFrame('',index=TURNOS,columns=range(7)); piv.columns=[str(c) for c in range(7)]; conf={str(c):st.column_config.SelectboxColumn(DIAS_SEMANA[c],options=pattern_opts) for c in range(7)}; ed=st.data_editor(piv,column_config=conf,use_container_width=True,key=f'pat_{w}'); edits.append((w,ed))
    if st.button('💾 Salvar padrão rotativo',type='primary'):
        rows=[]
        for w,ed in edits:
            for t in TURNOS:
                for wd in range(7):
                    n=str(ed.at[t,str(wd)]).strip() if pd.notna(ed.at[t,str(wd)]) else ''
                    if n: rows.append((w,wd,t,id_by_name[n],n))
        execute_transacional([('DELETE FROM fixed_schedule_4w',None),('INSERT INTO fixed_schedule_4w(week_num,weekday,shift_time,doctor_id,doctor_name) VALUES %s',rows)]); st.rerun()

elif page=='👥 Equipe':
    st.header('👥 Equipe médica')
    with st.form('add_doc',clear_on_submit=True):
        n=st.text_input('Nome do médico'); ok=st.form_submit_button('➕ Adicionar')
        if ok and n.strip(): execute_query('INSERT INTO doctors(name,ativo) VALUES(%s,TRUE) ON CONFLICT(name) DO UPDATE SET ativo=TRUE',(n.strip(),)); st.rerun()
    for _,r in df_docs.iterrows():
        a,b=st.columns([4,1]); a.write(f"{'🟢' if r['ativo'] else '⚪'} {r['name']}");
        if b.button('Inativar' if r['ativo'] else 'Reativar',key=f'doc_{r["id"]}'): execute_query('UPDATE doctors SET ativo=%s WHERE id=%s',(not bool(r['ativo']),int(r['id']))); st.rerun()

    if master and not df_docs.empty:
        with st.expander('✏️ Corrigir nome de médico'):
            rename_id=st.selectbox('Médico',df_docs['id'].astype(int).tolist(),format_func=lambda x:name_by_id.get(int(x),str(x)),key='rename_doctor_id')
            atual_nome=name_by_id.get(int(rename_id),''); novo_nome=st.text_input('Novo nome',value=atual_nome,key='rename_doctor_name')
            if st.button('Salvar novo nome',key='rename_doctor_save'):
                novo_nome=novo_nome.strip()
                if not novo_nome: st.error('O nome não pode ficar vazio.')
                elif novo_nome!=atual_nome and novo_nome in all_names: st.error('Já existe outro médico com esse nome.')
                else:
                    execute_transacional([
                        ('UPDATE doctors SET name=%s WHERE id=%s',(novo_nome,int(rename_id))),
                        ('UPDATE shift_schedule SET doctor_name=%s WHERE doctor_id=%s',(novo_nome,int(rename_id))),
                        ('UPDATE fixed_schedule_4w SET doctor_name=%s WHERE doctor_id=%s',(novo_nome,int(rename_id))),
                    ]); st.success('Nome atualizado sem perder o histórico.'); st.rerun()

elif page=='⚙️ Turnos e Valores':
    st.header('⚙️ Turnos e valores'); df=get_shift_types(); edit=df.copy(); edit['start_time']=edit['start_time'].astype(str).str[:5]; edit['end_time']=edit['end_time'].astype(str).str[:5]; ed=st.data_editor(edit,hide_index=True,use_container_width=True,disabled=['name'])
    if st.button('💾 Salvar turnos e valores',type='primary'):
        ops=[]
        for _,r in ed.iterrows(): ops.append(('UPDATE shift_types SET start_time=%s::time,end_time=%s::time,value=%s WHERE name=%s',(r['start_time'],r['end_time'],float(r['value']),r['name'])))
        execute_transacional(ops); st.rerun()

elif page=='💰 Fechamento RH':
    render_period_selector(); mes_num=int(st.session_state['period_month']); ano=int(st.session_state['period_year']); mes_nome=MESES[mes_num-1]; st.header(f'💰 Fechamento RH · {mes_nome} {ano}'); df=fetch_month_schedule(ano,mes_num); types=get_shift_types(); rows=[(pd.Timestamp(r['shift_date']).date(),r['shift_time'],r['doctor_name']) for _,r in df.iterrows()]; resumo=financial_summary_from_rows(rows,types); total=float(resumo['Total'].sum()) if not resumo.empty else 0; a,b,c=st.columns(3); a.metric('Custo da escala',f'R$ {total:,.2f}'); b.metric('Plantões',len(rows)); c.metric('Médicos',resumo['doctor_name'].nunique() if not resumo.empty else 0)
    if not resumo.empty:
        st.dataframe(resumo.rename(columns={'doctor_name':'Médico','Total_Plantões':'Plantões','Total':'Total (R$)'}),hide_index=True,use_container_width=True)
        schedule_sig=df[['shift_date','shift_time','doctor_name']].astype(str).to_csv(index=False) if not df.empty else ''
        types_sig=types[['name','start_time','end_time','value']].astype(str).to_csv(index=False) if not types.empty else ''
        pdf_key=hashlib.sha1(f'{ano}-{mes_num}|{schedule_sig}|{types_sig}'.encode('utf-8')).hexdigest()
        if st.session_state.get('rh_pdf_key')!=pdf_key:
            st.session_state.pop('rh_pdf',None); st.session_state['rh_pdf_key']=pdf_key
        if st.button('📄 Preparar PDF do Fechamento RH',type='primary'):
            calendar.setfirstweekday(calendar.MONDAY); st.session_state['rh_pdf']=generate_pdf_semanal(calendar.monthcalendar(ano,mes_num),schedule_to_pivot(df,ano,mes_num),resumo,mes_nome,ano,types)
        if st.session_state.get('rh_pdf'): st.download_button('⬇️ Baixar PDF oficial',data=st.session_state['rh_pdf'],file_name=f'Fechamento_RH_Escala_{mes_nome}_{ano}.pdf',mime='application/pdf')

elif page=='💾 Backup':
    st.header('💾 Backup e restauração')
    st.caption('O ZIP completo inclui equipe, escala, padrão rotativo, valores dos turnos e configurações.')
    if st.button('📦 Preparar backup completo',type='primary'): st.session_state['backup']=create_full_backup_zip()
    if st.session_state.get('backup'): st.download_button('⬇️ Baixar backup ZIP',data=st.session_state['backup'],file_name=f'backup_escala_{hoje:%Y%m%d}.zip',mime='application/zip')
    if not master:
        st.stop()
    st.divider(); st.subheader('Restaurar')
    st.warning('A restauração substitui dados. Um backup automático do estado atual é preparado antes da operação.')
    up=st.file_uploader('Backup ZIP completo ou CSV antigo da escala',type=['zip','csv']); conf=st.checkbox('Confirmo que quero substituir os dados abrangidos pelo arquivo.')
    if up and st.button('🚨 Restaurar backup',disabled=not conf):
        try:
            st.session_state['pre_restore_backup']=create_full_backup_zip()
            if up.name.lower().endswith('.csv'): restore_legacy_schedule_csv(up)
            else: restore_backup_zip(up)
        except Exception as e: st.error(f'Restauração cancelada/revertida: {e}')
        else: st.success('Backup restaurado.'); st.session_state.pop('backup',None); st.rerun()
    if st.session_state.get('pre_restore_backup'):
        st.download_button('🛟 Baixar backup automático anterior à última restauração',data=st.session_state['pre_restore_backup'],file_name=f'backup_pre_restore_{hoje:%Y%m%d}.zip',mime='application/zip')


elif page=='⏱️ Tracker de exames':
    from tracker_exames import render_tracker
    render_tracker(fetch_data, execute_query, fetch_doctors)

elif page == ACCESS and master:
    st.header('Gestão de acessos')
    accounts = fetch_data('SELECT login, role, active FROM help_private.accounts ORDER BY login')
    st.dataframe(accounts.rename(columns={'login':'Usuário', 'role':'Perfil', 'active':'Ativo'}), hide_index=True)
    with st.form('create_account', clear_on_submit=True):
        new_login = st.text_input('Novo usuário').strip().lower()
        new_role = st.selectbox('Perfil', list(ROLES), format_func=ROLES.get)
        new_password = st.text_input('Senha inicial', type='password')
        if st.form_submit_button('Criar usuário'):
            if not new_login or not new_password:
                st.error('Informe usuário e senha.')
            else:
                salt = os.urandom(16).hex()
                verifier = salt + ':' + password_digest(new_password, salt)
                try:
                    execute_query('INSERT INTO help_private.accounts(login,role,verifier) VALUES (%s,%s,%s)', (new_login,new_role,verifier))
                except psycopg2.errors.UniqueViolation:
                    st.error('Este usuário já existe.')
                else:
                    st.rerun()
    for row in accounts.itertuples(index=False):
        if row.login in ('master', login):
            continue
        with st.form('update_account_' + row.login):
            st.write(row.login)
            updated = st.selectbox('Perfil', list(ROLES), index=list(ROLES).index(row.role), format_func=ROLES.get, key='role_'+row.login)
            active = st.checkbox('Ativo', value=row.active, key='active_'+row.login)
            if st.form_submit_button('Salvar'):
                execute_query('UPDATE help_private.accounts SET role=%s, active=%s WHERE login=%s', (updated,active,row.login))
                st.rerun()
