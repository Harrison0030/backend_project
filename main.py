import sqlite3
import logging
from datetime import datetime, timedelta
import requests
from flask import Flask, request, jsonify, render_template

# ==============================================================================
# IMPROVED: Configuration Section
# All user-configurable parameters are moved here for easy access.
# ==============================================================================
# Location for weather forecast (Madurai, Tamil Nadu, India)
LATITUDE = 9.9252
LONGITUDE = 78.1198

# Crop and field details
# The start date is set to 45 days ago to simulate a crop in the "Development" stage.
PLANTING_START_DATE = datetime.now() - timedelta(days=45)
WATERING_AREA_SQ_METERS = 10  # Area to be watered in square meters
SOIL_DEPTH_METERS = 0.2  # Root zone depth in meters
SOIL_FIELD_CAPACITY_PERCENT = 30.0  # Max water the soil can hold

# Database file name
DATABASE_FILE = 'plant_watering.db'
# ==============================================================================

# CORRECTED: Use __name__ (with double underscores)
app = Flask(__name__)

# Set up logging to monitor the application's behavior
logging.basicConfig(level=logging.INFO, format='%(asctime)s - %(levelname)s - %(message)s')

# --- Database Functions ---

def connect_db():
    """Function to connect to the database."""
    conn = sqlite3.connect(DATABASE_FILE)
    return conn

def init_db():
    """Initialize the database and create tables if they don't exist."""
    conn = connect_db()
    cursor = conn.cursor()

    # Create the sensors table
    cursor.execute('''CREATE TABLE IF NOT EXISTS sensors (
                        id INTEGER PRIMARY KEY AUTOINCREMENT,
                        soil_moisture REAL,
                        temperature REAL,
                        humidity REAL,
                        timestamp TEXT
                     )''')

    # CORRECTED: Added the missing 'decisions' table
    cursor.execute('''CREATE TABLE IF NOT EXISTS decisions (
                        id INTEGER PRIMARY KEY AUTOINCREMENT,
                        decision TEXT,
                        water_amount REAL,
                        timestamp DATETIME DEFAULT CURRENT_TIMESTAMP
                     )''')
    conn.commit()
    conn.close()
    logging.info("Database initialized successfully.")


# --- API Endpoints ---

@app.route('/api/sensor_data', methods=['POST'])
def receive_sensor_data():
    """API endpoint to receive and store sensor data from a hardware device."""
    try:
        sensor_data = request.json
        soil_moisture = sensor_data.get('soil_moisture')
        temperature = sensor_data.get('temperature')
        humidity = sensor_data.get('humidity')

        if soil_moisture is None or temperature is None or humidity is None:
            return jsonify({'error': 'Missing sensor data'}), 400

        timestamp = datetime.now().strftime('%Y-%m-%d %H:%M:%S')

        conn = connect_db()
        cursor = conn.cursor()
        cursor.execute("INSERT INTO sensors (soil_moisture, temperature, humidity, timestamp) VALUES (?, ?, ?, ?)",
                       (soil_moisture, temperature, humidity, timestamp))
        conn.commit()
        conn.close()

        return jsonify({'message': 'Data stored successfully'}), 201

    except Exception as e:
        logging.error(f"Error in receive_sensor_data: {e}")
        return jsonify({'error': str(e)}), 500

@app.route('/api/watering_decision', methods=['GET'])
def watering_decision():
    """The core endpoint that analyzes data and makes a watering decision."""
    conn = connect_db()
    cursor = conn.cursor()
    cursor.execute("SELECT soil_moisture, temperature, humidity FROM sensors ORDER BY timestamp DESC LIMIT 1")
    sensor_data = cursor.fetchone()
    conn.close()

    if sensor_data is None:
        return jsonify({'error': 'No sensor data available. Please send sensor data first.'}), 404

    soil_moisture, temperature, humidity = sensor_data

    daily_forecast = get_daily_weather_forecast(LATITUDE, LONGITUDE)
    et0 = get_et0_from_openmeteo(LATITUDE, LONGITUDE)

    if daily_forecast and et0 is not None:
        # Get watering advice (e.g., "Watering needed")
        decision = analyze_watering_need(daily_forecast, soil_moisture, humidity)

        # Calculate the precise amount of water
        predicted_rainfall = daily_forecast['precipitation'][1]  # Tomorrow's rainfall
        kc = calculate_dynamic_kc(PLANTING_START_DATE)
        water_amount = calculate_water_amount(
            soil_moisture, WATERING_AREA_SQ_METERS, SOIL_DEPTH_METERS,
            predicted_rainfall, et0, kc, humidity, SOIL_FIELD_CAPACITY_PERCENT
        )

        # Refine the decision based on calculated water amount
        if "No watering needed" in decision and water_amount > 5: # Use a small threshold
            decision = f"Warning: Soil is drying. Consider watering {water_amount} liters."
            logging.warning(f"Water deficit of {water_amount}L detected despite 'No watering needed' advice.")

        # Save the final decision to the database
        conn = connect_db()
        cursor = conn.cursor()
        cursor.execute("INSERT INTO decisions (decision, water_amount) VALUES (?, ?)", (decision, water_amount))
        conn.commit()
        conn.close()

        return jsonify({
            'watering_decision': decision,
            'water_amount_liters': water_amount,
            'current_soil_moisture': soil_moisture,
            'current_humidity': humidity,
            'crop_coefficient_kc': round(kc, 2),
            'reference_evapotranspiration_et0': et0
        }), 200
    else:
        return jsonify({'error': 'Could not fetch weather data from external API.'}), 500


# --- Data Fetching and Analysis Logic ---

def get_daily_weather_forecast(latitude, longitude):
    """Query the Open-Meteo API for daily weather forecast data."""
    url = f"https://api.open-meteo.com/v1/forecast?latitude={latitude}&longitude={longitude}&daily=temperature_2m_max,temperature_2m_min,precipitation_sum&timezone=auto"
    try:
        response = requests.get(url)
        response.raise_for_status()
        weather_data = response.json()
        return {
            'dates': weather_data['daily']['time'],
            'max_temperatures': weather_data['daily']['temperature_2m_max'],
            'min_temperatures': weather_data['daily']['temperature_2m_min'],
            'precipitation': weather_data['daily']['precipitation_sum']
        }
    except requests.exceptions.RequestException as e:
        logging.error(f"Error fetching weather data: {e}")
        return None

def get_et0_from_openmeteo(latitude, longitude):
    """Fetch the ET₀ (reference evapotranspiration) from Open-Meteo API."""
    url = f"https://api.open-meteo.com/v1/forecast?latitude={latitude}&longitude={longitude}&hourly=et0_fao_evapotranspiration&timezone=auto"
    try:
        response = requests.get(url)
        response.raise_for_status()
        data = response.json()
        et0_values = data['hourly']['et0_fao_evapotranspiration']
        # Sum up the hourly ET0 for the next 24 hours to get a daily value
        daily_et0 = sum(et0_values[:24])
        if daily_et0 <= 0:
            daily_et0 = 1.0  # Fallback for night or non-growing periods
        logging.info(f"Fetched ET₀ from Open-Meteo: {daily_et0:.2f} mm/day")
        return daily_et0
    except Exception as e:
        logging.error(f"Failed to fetch ET₀: {e}")
        return None

def analyze_watering_need(daily_forecast, soil_moisture, humidity):
    """Makes a qualitative decision on whether to water based on a set of rules."""
    moisture_threshold = 30.0
    critical_moisture_threshold = 15.0
    humidity_threshold = 40.0
    precipitation_threshold_mm = 1.0 # 1 mm of rain is significant enough

    logging.info(f"Analyzing need with Soil Moisture: {soil_moisture}%, Humidity: {humidity}%")

    if soil_moisture >= moisture_threshold:
        return "No watering needed; soil moisture is sufficient."

    today_precipitation = daily_forecast['precipitation'][0]
    tomorrow_precipitation = daily_forecast['precipitation'][1]

    if today_precipitation > precipitation_threshold_mm:
        return "No watering needed; rain is expected today."

    if tomorrow_precipitation > precipitation_threshold_mm:
        if soil_moisture < critical_moisture_threshold:
            return "Minimal watering needed; soil is very dry but rain is expected tomorrow."
        else:
            return "No watering needed; rain is expected tomorrow."

    if humidity < humidity_threshold:
        return "Watering needed; humidity is low and no significant rain is expected."

    if daily_forecast['max_temperatures'][1] > daily_forecast['max_temperatures'][0] + 3:
        return "Watering needed; temperature is expected to increase significantly."

    return "Watering needed; soil moisture is low and no rain or extreme conditions are expected."


def calculate_dynamic_kc(start_date, current_date=None):
    """Calculate the crop coefficient (Kc) dynamically based on growth stages."""
    if current_date is None:
        current_date = datetime.now()

    days_elapsed = (current_date - start_date).days

    # Potato growth stages and Kc values (example)
    growth_stages = [
        {"stage": "Initial", "days": 20, "kc": 0.5},
        {"stage": "Development", "days": 30, "kc": 0.8},
        {"stage": "Mid-Season", "days": 40, "kc": 1.15},
        {"stage": "Late-Season", "days": 30, "kc": 0.75},
    ]

    cumulative_days = 0
    for stage in growth_stages:
        cumulative_days += stage["days"]
        if days_elapsed <= cumulative_days:
            logging.info(f"Crop is in '{stage['stage']}' stage ({days_elapsed} days old). Kc = {stage['kc']}")
            return stage["kc"]

    # Default to the last stage Kc if beyond defined stages
    return growth_stages[-1]["kc"]

def calculate_water_amount(soil_moisture, area, soil_depth, predicted_rainfall, et0, kc, humidity, field_capacity):
    """
    IMPROVED: This function now uses a more standard soil water balance equation.
    Calculates the amount of water to apply in liters.
    """
    # 1. Calculate Crop Evapotranspiration (ETc) - the amount of water the crop will use today.
    etc = et0 * kc  # ETc in mm/day

    # 2. Calculate water amounts in millimeters of depth
    soil_depth_mm = soil_depth * 1000
    max_water_mm = (field_capacity / 100) * soil_depth_mm # Water at field capacity
    current_water_mm = (soil_moisture / 100) * soil_depth_mm # Current water in soil

    # 3. Calculate water deficit
    # Deficit = (Max Water - Current Water) + Water Crop Will Use - Rain Expected
    water_deficit_mm = (max_water_mm - current_water_mm) + etc - predicted_rainfall

    # Apply humidity adjustment to the deficit
    if humidity < 30:
        water_deficit_mm *= 1.15  # Increase by 15% if humidity is very low
    elif humidity > 80:
        water_deficit_mm *= 0.90  # Decrease by 10% if humidity is very high

    # Ensure deficit is not negative (don't water if there's a surplus)
    water_deficit_mm = max(0, water_deficit_mm)

    # 4. Convert deficit from mm of depth to liters of volume
    # (1 mm of water over 1 m² area is 1 liter)
    water_to_apply_liters = water_deficit_mm * area

    logging.info(f"Water Calculation: ETc={etc:.2f}mm, Deficit={water_deficit_mm:.2f}mm, Liters={water_to_apply_liters:.2f}L")

    return round(water_to_apply_liters)

# --- Frontend Routes ---

@app.route('/')
def index():
    """Serves the main dashboard page.
    NOTE: Requires a 'templates/index.html' file to exist.
    """
    return render_template('index.html')

@app.route('/data')
def get_latest_sensor_data_json():
    """Provides the latest sensor data as JSON for the frontend."""
    conn = connect_db()
    cursor = conn.cursor()
    cursor.execute("SELECT temperature, humidity, soil_moisture FROM sensors ORDER BY timestamp DESC LIMIT 1")
    data = cursor.fetchone()
    conn.close()

    if data:
        return jsonify({'temperature': data[0], 'humidity': data[1], 'soil_moisture': data[2]})
    else:
        return jsonify({'temperature': 0, 'humidity': 0, 'soil_moisture': 0})

@app.route('/past_decisions')
def get_past_decisions_json():
    """Provides the last 10 watering decisions as JSON for the frontend."""
    conn = connect_db()
    # CORRECTED: Ensure column names match the SELECT statement
    conn.row_factory = sqlite3.Row # Allows accessing columns by name
    cursor = conn.cursor()
    cursor.execute("SELECT decision, water_amount, timestamp FROM decisions ORDER BY timestamp DESC LIMIT 10")
    decisions_rows = cursor.fetchall()
    conn.close()
    # Convert row objects to a list of dictionaries
    decisions_list = [dict(row) for row in decisions_rows]
    return jsonify(decisions_list)

# --- Main Execution ---

# CORRECTED: Use __name__ == '__main__'
if __name__ == '__main__':
    init_db()  # Initialize the database on startup
    # IMPROVED: Set debug=False for production use.
    app.run(host='0.0.0.0', port=5000, debug=False)
