import os
import sqlite3
import pandas as pd
import plotly.express as px
import streamlit as st

st.set_page_config(
    page_title="Мониторинг климата (SQLite)", layout="wide", page_icon=""
)
st.title("Автоматический дашборд климатических данных")


DB_NAME = "climate_data.db"

# Пороги и гистерезис для всех показателей
PPM_LIMIT = 1400
PPM_RESET = 1350

TEMP_MIN = 18.0
TEMP_MIN_RESET = 18.5
TEMP_MAX = 26.0
TEMP_MAX_RESET = 25.5

HUM_MIN = 40.0
HUM_MIN_RESET = 41.0
HUM_MAX = 60.0
HUM_MAX_RESET = 59.0

if not os.path.exists(DB_NAME):
    st.warning(
        f"Файл базы данных '{DB_NAME}' не найден в текущей директории ({os.getcwd()}). "
        f"Будет создан новый файл. Если у вас уже есть база, укажите правильный путь к ней в коде в переменной DB_NAME."
    )


@st.cache_resource
def init_db():
    conn = sqlite3.connect(DB_NAME, check_same_thread=False)
    cursor = conn.cursor()
    cursor.execute(
        """
        CREATE TABLE IF NOT EXISTS sensor_data (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            timestamp TEXT,
            temperature REAL,
            humidity REAL,
            ppm INTEGER,
            device_id TEXT
        )
        """
    )
    cursor.execute(
        """
        CREATE TABLE IF NOT EXISTS violations (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            timestamp TEXT,
            metric TEXT,
            direction TEXT,
            value REAL,
            threshold REAL,
            device_id TEXT,
            resolved_at TEXT
        )
        """
    )
    # На случай миграции со старой схемы таблицы violations без столбца direction
    cursor.execute("PRAGMA table_info(violations)")
    columns = [col[1] for col in cursor.fetchall()]
    if "direction" not in columns:
        cursor.execute("ALTER TABLE violations ADD COLUMN direction TEXT")

    conn.commit()
    return conn


db_conn = init_db()


def load_climate_data(conn):
    query = "SELECT timestamp, temperature, humidity, ppm, device_id FROM readings"
    df_raw = pd.read_sql_query(query, conn)

    if not df_raw.empty:
        df_raw["timestamp"] = pd.to_datetime(df_raw["timestamp"])
        df_raw = df_raw.sort_values("timestamp").reset_index(drop=True)
    return df_raw


def load_violations(conn):
    query = (
        "SELECT id, timestamp, metric, direction, value, threshold, device_id, resolved_at "
        "FROM violations ORDER BY timestamp DESC"
    )
    df_viol = pd.read_sql_query(query, conn)
    if not df_viol.empty:
        df_viol["timestamp"] = pd.to_datetime(df_viol["timestamp"])
    return df_viol


def sync_metric_violations(
    conn,
    df,
    metric,
    column_name,
    low_limit=None,
    low_reset=None,
    high_limit=None,
    high_reset=None,
):
    """
    Универсальная функция фиксации нарушений по заданному показателю.
    Поддерживает нижний предел (low), верхний предел (high) или оба сразу.
    Записывает нарушение один раз за эпизод с учетом гистерезиса.
    """
    if df.empty or column_name not in df.columns:
        return

    cursor = conn.cursor()

    # Загружаем открытые нарушения для этого показателя
    cursor.execute(
        """
        SELECT id, timestamp, direction FROM violations
        WHERE metric = ? AND resolved_at IS NULL
        ORDER BY id ASC
        """,
        (metric,),
    )
    open_rows = cursor.fetchall()

    # Словарь активных нарушений: {direction: {"id": id, "ts": ts}}
    active_violations = {}
    for v_id, v_ts, v_dir in open_rows:
        active_violations[v_dir or "default"] = {
            "id": v_id,
            "ts": pd.to_datetime(v_ts),
        }

    for _, row in df.iterrows():
        ts = row["timestamp"]
        val = row[column_name]
        dev_id = row["device_id"]

        if pd.isna(val):
            continue

        val = float(val)

        # --- Проверка нижнего порога ---
        if low_limit is not None:
            active_low = active_violations.get("low")
            if active_low is None:
                if val < low_limit:
                    ts_str = ts.isoformat()
                    cursor.execute(
                        """
                        INSERT INTO violations (timestamp, metric, direction, value, threshold, device_id, resolved_at)
                        VALUES (?, ?, 'low', ?, ?, ?, NULL)
                        """,
                        (ts_str, metric, val, float(low_limit), dev_id),
                    )
                    active_violations["low"] = {
                        "id": cursor.lastrowid,
                        "ts": ts,
                    }
            else:
                reset_thresh = low_reset if low_reset is not None else low_limit
                if ts > active_low["ts"] and val >= reset_thresh:
                    cursor.execute(
                        """
                        UPDATE violations
                        SET resolved_at = ?
                        WHERE metric = ? AND direction = 'low' AND resolved_at IS NULL
                        """,
                        (ts.isoformat(), metric),
                    )
                    active_violations.pop("low", None)

        # --- Проверка верхнего порога ---
        if high_limit is not None:
            active_high = active_violations.get("high")
            if active_high is None:
                if val > high_limit:
                    ts_str = ts.isoformat()
                    cursor.execute(
                        """
                        INSERT INTO violations (timestamp, metric, direction, value, threshold, device_id, resolved_at)
                        VALUES (?, ?, 'high', ?, ?, ?, NULL)
                        """,
                        (ts_str, metric, val, float(high_limit), dev_id),
                    )
                    active_violations["high"] = {
                        "id": cursor.lastrowid,
                        "ts": ts,
                    }
            else:
                reset_thresh = high_reset if high_reset is not None else high_limit
                if ts > active_high["ts"] and val <= reset_thresh:
                    cursor.execute(
                        """
                        UPDATE violations
                        SET resolved_at = ?
                        WHERE metric = ? AND direction = 'high' AND resolved_at IS NULL
                        """,
                        (ts.isoformat(), metric),
                    )
                    active_violations.pop("high", None)

    conn.commit()


def sync_all_violations(conn, df):
    sync_metric_violations(
        conn,
        df,
        metric="temperature",
        column_name="temperature",
        low_limit=TEMP_MIN,
        low_reset=TEMP_MIN_RESET,
        high_limit=TEMP_MAX,
        high_reset=TEMP_MAX_RESET,
    )
    sync_metric_violations(
        conn,
        df,
        metric="humidity",
        column_name="humidity",
        low_limit=HUM_MIN,
        low_reset=HUM_MIN_RESET,
        high_limit=HUM_MAX,
        high_reset=HUM_MAX_RESET,
    )
    sync_metric_violations(
        conn,
        df,
        metric="ppm",
        column_name="ppm",
        high_limit=PPM_LIMIT,
        high_reset=PPM_RESET,
    )


def format_violation_details(row):
    metric = row["metric"]
    direction = row["direction"]
    threshold = row["threshold"]

    metric_names = {
        "temperature": "Температура",
        "humidity": "Влажность",
        "ppm": "CO₂",
    }
    label = metric_names.get(metric, metric)

    if direction == "low":
        return f"{label} ниже порога (< {threshold:g})"
    if direction == "high":
        return f"{label} выше порога (> {threshold:g})"
    return f"{label} (порог {threshold:g})"


@st.fragment(run_every=5)
def render_dashboard():
    df = load_climate_data(db_conn)

    if df.empty:
        st.info(
            f"В таблице 'sensor_data' внутри файла '{DB_NAME}' сейчас 0 записей. "
            f"Убедитесь, что ваш скрипт записи отправляет данные именно в эту таблицу."
        )

        if st.button("Сгенерировать одну тестовую запись"):
            from datetime import datetime

            cursor = db_conn.cursor()
            cursor.execute(
                "INSERT INTO sensor_data (timestamp, temperature, humidity, ppm, device_id) VALUES (?, ?, ?, ?, ?)",
                (datetime.now().isoformat(), 24.5, 45.0, 600, "TEST_DEV"),
            )
            db_conn.commit()
            st.rerun()
        return

    sync_all_violations(db_conn, df)
    df_violations = load_violations(db_conn)

    latest_row = df.iloc[-1]

    st.subheader("Текущее состояние датчика")
    col1, col2, col3, col4, col5 = st.columns(5)

    with col1:
        st.metric(label="🌡️ Температура", value=f"{latest_row['temperature']} °C")
    with col2:
        st.metric(label="💧 Влажность", value=f"{latest_row['humidity']} %")
    with col3:
        st.metric(label="🍃 Уровень CO₂", value=f"{latest_row['ppm']} ppm")
    with col4:
        st.metric(label="⚠️ Всего нарушений", value=len(df_violations))
    with col5:
        last_time_str = latest_row["timestamp"].strftime("%d.%m.%Y %H:%M:%S")
        st.metric(label="🕒 Последнее обновление", value=last_time_str)

    if not df_violations.empty:
        c_t, c_h, c_p = st.columns(3)
        c_t.caption(
            f"Нарушений температуры: {(df_violations['metric'] == 'temperature').sum()}"
        )
        c_h.caption(
            f"Нарушений влажности: {(df_violations['metric'] == 'humidity').sum()}"
        )
        c_p.caption(
            f"Нарушений CO₂: {(df_violations['metric'] == 'ppm').sum()}"
        )

    st.markdown("---")

    # --- интерактивные графики ---
    st.subheader("📈 Исторические тренды")

    tab_temp, tab_hum, tab_co2 = st.tabs(
        ["Температура (°C)", "Влажность (%)", "Уровень CO₂ (ppm)"]
    )

    with tab_temp:
        fig_temp = px.line(
            df,
            x="timestamp",
            y="temperature",
            title="Изменение температуры со временем",
            markers=True,
        )
        fig_temp.update_layout(
            xaxis_title="Время", yaxis_title="Градусы Цельсия (°C)"
        )
        fig_temp.add_hline(
            y=TEMP_MIN,
            line_dash="dash",
            line_color="blue",
            annotation_text="Общий минимум (18 °C)",
            annotation_position="bottom right",
        )
        fig_temp.add_hline(
            y=22,
            line_dash="dot",
            line_color="green",
            annotation_text="Оптимум зима (22 °C)",
            annotation_position="top left",
        )
        fig_temp.add_hline(
            y=TEMP_MAX,
            line_dash="dot",
            line_color="orange",
            annotation_text="Оптимум лето / максимум (26 °C)",
            annotation_position="top right",
        )
        st.plotly_chart(fig_temp, use_container_width=True)

    with tab_hum:
        fig_hum = px.line(
            df,
            x="timestamp",
            y="humidity",
            title="Изменение влажности со временем",
            markers=True,
        )
        fig_hum.update_traces(line_color="#2b7bba")
        fig_hum.update_layout(xaxis_title="Время", yaxis_title="Влажность (%)")
        fig_hum.add_hline(
            y=HUM_MIN,
            line_dash="dash",
            line_color="orange",
            annotation_text="Минимум (40 %)",
            annotation_position="bottom right",
        )
        fig_hum.add_hline(
            y=HUM_MAX,
            line_dash="dash",
            line_color="red",
            annotation_text="Максимум (60 %)",
            annotation_position="top right",
        )
        st.plotly_chart(fig_hum, use_container_width=True)

    with tab_co2:
        fig_co2 = px.line(
            df,
            x="timestamp",
            y="ppm",
            title="Концентрация углекислого газа (CO₂)",
            markers=True,
        )
        fig_co2.update_traces(line_color="#2ca02c")
        fig_co2.update_layout(xaxis_title="Время", yaxis_title="Доля на миллион (ppm)")
        fig_co2.add_hline(
            y=1000,
            line_dash="dot",
            line_color="orange",
            annotation_text="Хорошее качество (до 1000 ppm)",
            annotation_position="bottom right",
        )
        fig_co2.add_hline(
            y=PPM_LIMIT,
            line_dash="dash",
            line_color="red",
            annotation_text="Граница нормы (1400 ppm)",
            annotation_position="top right",
        )
        st.plotly_chart(fig_co2, use_container_width=True)

    st.markdown("---")
    st.subheader("📋 Журнал нарушений микроклимата")

    if df_violations.empty:
        st.success("Нарушений заданных порогов пока не зафиксировано.")
    else:
        display_df = df_violations.copy()
        display_df["Дата и время нарушения"] = display_df["timestamp"].dt.strftime(
            "%d.%m.%Y %H:%M:%S"
        )
        display_df["Тип нарушения"] = display_df.apply(
            format_violation_details, axis=1
        )
        display_df["Значение"] = display_df["value"]
        display_df["Устройство"] = display_df["device_id"]
        display_df["Статус"] = display_df["resolved_at"].apply(
            lambda x: "В норме" if pd.notna(x) else "Нарушение активно"
        )

        st.dataframe(
            display_df[
                [
                    "Дата и время нарушения",
                    "Тип нарушения",
                    "Значение",
                    "Устройство",
                    "Статус",
                ]
            ],
            use_container_width=True,
            hide_index=True,
        )

    st.caption("🔄 Данные обновляются автоматически каждые 5 секунд.")


render_dashboard()