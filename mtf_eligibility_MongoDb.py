import pandas as pd
from datetime import datetime
import requests
import time
import os
import logging
from pymongo import MongoClient
from dotenv import load_dotenv
import smtplib
from email.message import EmailMessage

# Load environment config from .env
def load_env():
    load_dotenv()
    config = {
        'MONGO_URI': os.getenv('MONGO_URI'),
        'MONGO_DB': os.getenv('MONGO_DB'),
        'MONGO_COLLECTION': os.getenv('MONGO_COLLECTION'),
        'SENDER_EMAIL': os.getenv('SENDER_EMAIL'),
        'SENDER_PASSWORD': os.getenv('SENDER_PASSWORD'),
        'RECIPIENTS': os.getenv('RECIPIENTS').split(','),
        'NSE_ARCHIVES_BASE': os.getenv('NSE_ARCHIVES_BASE'),
        'USER_AGENT': os.getenv('USER_AGENT'),
    }
    return config

def create_date_folder(trade_date_str):
    trade_date = datetime.strptime(trade_date_str, '%d-%m-%Y')
    date_folder = f"./{trade_date.year}/{trade_date.month:02d}/{trade_date.day:02d}"
    os.makedirs(date_folder, exist_ok=True)
    return date_folder

def setup_logging(date_folder):
    log_filename = os.path.join(date_folder, 'nse_mtf_calc.log')
    for handler in logging.root.handlers[:]:
        logging.root.removeHandler(handler)
    logging.basicConfig(
        level=logging.INFO,
        format='%(asctime)s - %(levelname)s - %(message)s',
        handlers=[
            logging.FileHandler(log_filename),
            logging.StreamHandler()
        ]
    )
    return logging.getLogger(__name__)

def nse_urlfetch(url, logger, headers):
    session = requests.Session()
    session.headers.update(headers)
    logger.info("Establishing session with NSE")
    session.get("https://www.nseindia.com", timeout=20)
    time.sleep(1)
    response = session.get(url, timeout=30)
    if response.status_code == 200:
        return response
    if response.status_code == 404:
        raise FileNotFoundError(f"{url} not found (404)")
    if response.status_code == 403:
        raise PermissionError(f"{url} access denied (403)")
    raise Exception(f"HTTP {response.status_code}: {response.text[:200]}")

def ensure_file_downloaded(file_path, url, desc, logger, headers):
    if os.path.exists(file_path):
        mod_time = datetime.fromtimestamp(os.path.getmtime(file_path))
        logger.info(f"{desc} exists: {file_path} (Modified: {mod_time:%d-%m-%Y %H:%M})")
    else:
        logger.info(f"{desc} missing. Downloading from {url}")
        resp = nse_urlfetch(url, logger, headers)
        with open(file_path, 'wb') as f:
            f.write(resp.content)
        logger.info(f"{desc} downloaded: {file_path}")

def parse_nse_file_manually(file_path, record_type, logger):
    rows = []
    with open(file_path, 'r', encoding='utf-8') as f:
        for line in f:
            parts = line.strip().split(',')
            if parts and parts[0] == record_type:
                rows.append(parts)
    logger.info(f"Parsed {len(rows)} records from {os.path.basename(file_path)}")
    return rows

def read_category_file(file_path, logger):
    rows = parse_nse_file_manually(file_path, '20', logger)
    cols = ['Record_Type','Security_Symbol','Security_Series','ISIN','Security_Category','Impact_Cost']
    df = pd.DataFrame(rows).iloc[:, :len(cols)]
    df.columns = cols[:df.shape[1]]
    before_cat = len(df)
    df['Security_Category'] = pd.to_numeric(df['Security_Category'], errors='coerce')
    df = df[df['Security_Category'] == 1]
    logger.info(f"Category file: kept {len(df)} of {before_cat} records with Security_Category=1")
    before_series = len(df)
    df = df[df['Security_Series'] == 'EQ']
    logger.info(f"Category file: kept {len(df)} of {before_series} records with Security_Series='EQ'")
    return df

def read_var_file(file_path, logger):
    rows = parse_nse_file_manually(file_path, '20', logger)
    cols = ['Record_Type','Symbol','Series','ISIN','SecurityVaR','Filler',
            'VaRMargin','ExtremeLossRate','AdhocMargin','DailyMarginRate']
    df = pd.DataFrame(rows)
    df.columns = cols[:df.shape[1]]
    total = len(df)
    df = df[df['Series'] == 'EQ']
    kept = len(df)
    excluded = total - kept
    logger.info(f"VAR file: kept {kept} of {total} records with Series='EQ'")
    logger.info(f"VAR file: excluded {excluded} records with non-EQ series")
    for c in ['SecurityVaR','VaRMargin','ExtremeLossRate','AdhocMargin','DailyMarginRate']:
        if c in df.columns:
            df.loc[:, c] = pd.to_numeric(df[c], errors='coerce').fillna(0)
    return df

def save_to_mongodb(df, logger, config):
    client = MongoClient(config['MONGO_URI'])
    db = client[config['MONGO_DB']]
    collection = db[config['MONGO_COLLECTION']]
    records = df.to_dict(orient='records')
    if records:
        result = collection.insert_many(records)
        logger.info(f"Inserted {len(result.inserted_ids)} records into MongoDB collection '{config['MONGO_COLLECTION']}'")
    else:
        logger.info("No records to insert into MongoDB")
    client.close()

def send_email_with_attachment(config, recipients, subject, body, attachment_path, logger):
    msg = EmailMessage()
    msg['From'] = config['SENDER_EMAIL']
    msg['To'] = ', '.join(recipients)
    msg['Subject'] = subject
    msg.set_content(body)
    with open(attachment_path, 'rb') as f:
        file_data = f.read()
        file_name = os.path.basename(attachment_path)
    msg.add_attachment(file_data, maintype='application', subtype='octet-stream', filename=file_name)
    try:
        with smtplib.SMTP_SSL('smtp.gmail.com', 465) as smtp:
            smtp.login(config['SENDER_EMAIL'], config['SENDER_PASSWORD'])
            smtp.send_message(msg)
            logger.info(f"Email sent successfully to {len(recipients)} recipients")
    except Exception as e:
        logger.error(f"Failed to send email: {e}")

def process_mtf_eligibility(trade_date_str):
    config = load_env()
    date_folder = create_date_folder(trade_date_str)
    logger = setup_logging(date_folder)
    logger.info(f"Processing date: {trade_date_str}")
    # File paths
    cat_path = os.path.join(date_folder, 'C_CATG.T01')
    ensure_file_downloaded(
        cat_path,
        f"{config['NSE_ARCHIVES_BASE']}/content/nsccl/C_CATG.T01",
        "Category file",
        logger,
        {'User-Agent': config['USER_AGENT']}
    )
    date_fmt = datetime.strptime(trade_date_str, '%d-%m-%Y').strftime('%d%m%Y')
    var_path = os.path.join(date_folder, f"C_VAR1_{date_fmt}_1.DAT")
    ensure_file_downloaded(
        var_path,
        f"{config['NSE_ARCHIVES_BASE']}/archives/nsccl/var/C_VAR1_{date_fmt}_1.DAT",
        "VAR file",
        logger,
        {'User-Agent': config['USER_AGENT']}
    )
    # Reading and filtering DataFrames
    category_df = read_category_file(cat_path, logger)
    var_df = read_var_file(var_path, logger)
    # Merge and find unmatched records
    cat_only = category_df.merge(
        var_df,
        how='left',
        left_on=['Security_Symbol', 'ISIN'],
        right_on=['Symbol', 'ISIN'],
        indicator=True
    )
    unmatched_cat = cat_only[cat_only['_merge'] == 'left_only']
    unmatched_cat_file = os.path.join(date_folder, 'unmatched_category_records.csv')
    unmatched_cat.to_csv(unmatched_cat_file, index=False)
    logger.info(f"Unmatched category records saved to {unmatched_cat_file}")
    var_only = var_df.merge(
        category_df,
        how='left',
        left_on=['Symbol', 'ISIN'],
        right_on=['Security_Symbol', 'ISIN'],
        indicator=True
    )
    unmatched_var = var_only[var_only['_merge'] == 'left_only']
    unmatched_var_file = os.path.join(date_folder, 'unmatched_var_records.csv')
    unmatched_var.to_csv(unmatched_var_file, index=False)
    logger.info(f"Unmatched VAR records saved to {unmatched_var_file}")
    merged = pd.merge(
        var_df,
        category_df[['Security_Symbol']],
        how='inner',
        left_on='Symbol',
        right_on='Security_Symbol'
    ).drop(columns=['Security_Symbol'])

    logger.info(f"Merged records: {len(merged)}")

    # merged = pd.merge(
    #     category_df, var_df, how='inner',
    #     left_on=['ISIN'], right_on=['ISIN']
    # )
    logger.info(f"Merged records: {len(merged)}")
    merged['DuplicateCount'] = merged.groupby(['Symbol','ISIN'])['ISIN'].transform('count')
    dup_info = merged.groupby(['Symbol','ISIN'])['ISIN'].count().reset_index(name='Count')
    dup_info = dup_info[dup_info['Count'] > 1]
    if not dup_info.empty:
        logger.info("Duplicate Symbol counts:")
        for _, row in dup_info.iterrows():
            logger.info(f"  {row['Symbol']} (ISIN {row['ISIN']}): {row['Count']}")
    calc = merged[['ISIN','Symbol','VaRMargin','ExtremeLossRate','AdhocMargin','DuplicateCount']].copy()
    logger.info("Starting margin calculations")
    calc['Normal_Margin'] = 20 + calc['AdhocMargin']
    logger.info(
        f"Normal_Margin: min={calc['Normal_Margin'].min():.2f}, max={calc['Normal_Margin'].max():.2f}, mean={calc['Normal_Margin'].mean():.2f}"
    )
    calc['VaR_Component'] = calc['VaRMargin'] + calc['ExtremeLossRate'] * 5
    logger.info(
        f"VaR_Component: min={calc['VaR_Component'].min():.2f}, max={calc['VaR_Component'].max():.2f}, mean={calc['VaR_Component'].mean():.2f}"
    )
    calc['%Terms'] = calc[['Normal_Margin','VaR_Component']].max(axis=1)
    logger.info(
        f"Raw %Terms: min={calc['%Terms'].min():.2f}, max={calc['%Terms'].max():.2f}, mean={calc['%Terms'].mean():.2f}"
    )
    calc['%Terms'] = calc['%Terms'].apply(lambda x: max(x, 20)).round(2)
    logger.info(
        f"Floored %Terms: min={calc['%Terms'].min():.2f}, max={calc['%Terms'].max():.2f}, mean={calc['%Terms'].mean():.2f}"
    )
    calc['Emarg'] = 'Y'
    logger.info("Emarg flag set for all records")
    final = calc[['ISIN','Emarg','Symbol','%Terms']].copy()
    initial_cnt = len(final)
    final = final[final['%Terms'] <= 100]
    excluded_cnt = initial_cnt - len(final)
    logger.info(f"Excluded {excluded_cnt} records with 100% margin")
    before_dropna = len(final)
    final = final.dropna(subset=['ISIN','Symbol'])
    logger.info(f"Dropped {before_dropna - len(final)} empty rows")
    output_file = os.path.join(date_folder, 'mtf_eligibility.csv')
    final.to_csv(output_file, index=False, lineterminator="\n")
    logger.info(f"Saved final output: {output_file}")
    save_to_mongodb(final, logger, config)
    subject = f"MTF Eligibility Report for {trade_date_str}"
    body = f"Dear user,\n\nPlease find attached the MTF Eligibility report for {trade_date_str}.\n\nBest regards,\nYour Team"
    send_email_with_attachment(config, config['RECIPIENTS'], subject, body, output_file, logger)
    print(f"\n✅ Completed. Files in {date_folder}")
    return True

if __name__ == "__main__":
    today = datetime.now().strftime('%d-%m-%Y')
    process_mtf_eligibility(today)
