import os
import sys
import re
import json
import time
import random
import logging
from datetime import datetime
from bs4 import BeautifulSoup
from curl_cffi import requests

# -----------------------------------------------------------------------------
# 1. SETUP & CONFIGURATION
# -----------------------------------------------------------------------------

def load_config(config_path="config.json"):
    """Loads configuration from a JSON file."""
    if not os.path.exists(config_path):
        print(f"ERROR: {config_path} not found. Please create one.")
        sys.exit(1)
    with open(config_path, "r", encoding="utf-8") as f:
        return json.load(f)

def setup_logging():
    """
    Configures logging to print to both the console and a timestamped log file.
    This creates an audit trail for every scraping session.
    """
    os.makedirs("logs", exist_ok=True)
    timestamp = datetime.now().strftime("%Y%m%d_%H%M%S")
    log_file = f"logs/run_{timestamp}.log"

    # Create a custom logger
    logger = logging.getLogger("NovelBinScraper")
    logger.setLevel(logging.INFO)

    # Format for the logs: [YYYY-MM-DD HH:MM:SS] [LEVEL] Message
    formatter = logging.Formatter('[%(asctime)s] [%(levelname)s]: %(message)s', datefmt='%Y-%m-%d %H:%M:%S')

    # Console Handler
    console_handler = logging.StreamHandler(sys.stdout)
    console_handler.setFormatter(formatter)
    logger.addHandler(console_handler)

    # File Handler
    file_handler = logging.FileHandler(log_file, encoding='utf-8')
    file_handler.setFormatter(formatter)
    logger.addHandler(file_handler)

    return logger

CONFIG = load_config()
logger = setup_logging()

# -----------------------------------------------------------------------------
# 2. UTILITY FUNCTIONS
# -----------------------------------------------------------------------------

def sanitize_filename(title):
    """
    Removes invalid characters from chapter titles to create safe filenames
    for Linux, Windows, and macOS.
    Example: "Chapter 1: The Hero?!" -> "chapter-1-the-hero"
    """
    # Replace invalid chars with an empty string
    clean_title = re.sub(r'[\\/*?:"<>|]', "", title)
    # Replace spaces and underscores with hyphens
    clean_title = re.sub(r'[\s_]+', "-", clean_title)
    # Lowercase and remove leading/trailing hyphens
    return clean_title.strip("-").lower()

def handle_critical_failure(reason):
    """
    A centralized exit hook. If the scraper fails repeatedly, it ends here.
    In the future, you can add Discord/Telegram webhooks here to notify you.
    """
    logger.error(f"CRITICAL FAILURE: {reason}")
    logger.info("Exiting to protect IP from being permanently blocked.")
    # Here you could add: requests.post("your_webhook_url", json={"content": "Scraper crashed!"})
    sys.exit(1)

# -----------------------------------------------------------------------------
# 3. CORE SCRAPING ENGINE
# -----------------------------------------------------------------------------

def fetch_with_retry(url):
    """
    Downloads a URL using curl_cffi to bypass Cloudflare.
    Implements randomized User-Agents and Exponential Backoff for 403 blocks.
    """
    sleep_cfg = CONFIG["sleep_settings"]
    max_retries = sleep_cfg["max_retries"]
    backoff = sleep_cfg["backoff_factor"]
    
    for attempt in range(max_retries + 1):
        # Pick a random User-Agent for this request
        user_agent = random.choice(CONFIG["user_agents"])
        
        try:
            # We use impersonate="chrome" to mimic a real browser fingerprint
            response = requests.get(
                url, 
                impersonate="chrome", 
                headers={"User-Agent": user_agent},
                timeout=15
            )
            
            # Check if Cloudflare blocked us or if page not found
            if response.status_code == 200:
                return response.text
            elif response.status_code == 404:
                logger.warning(f"Page not found (404): {url}")
                return None
            else:
                logger.warning(f"Received status code {response.status_code} for {url}")
                
        except Exception as e:
            logger.warning(f"Request failed: {str(e)}")

        # If we reach here, the request failed. Apply Exponential Backoff.
        if attempt < max_retries:
            base_sleep = random.uniform(sleep_cfg["min_seconds"], sleep_cfg["max_seconds"])
            sleep_time = base_sleep * (backoff ** attempt)
            logger.info(f"Retrying in {sleep_time:.2f} seconds... (Attempt {attempt+1}/{max_retries})")
            time.sleep(sleep_time)
            
    # If loop finishes without returning, we failed too many times
    handle_critical_failure(f"Failed to fetch {url} after {max_retries} retries.")

def preflight_toc(novel_url, output_dir):
    """
    Fetches the main novel page to get all chapter URLs.
    Compares against local files to find where we should resume.
    """
    logger.info(f"Running Preflight on {novel_url}")
    html = fetch_with_retry(novel_url)
    if not html:
        handle_critical_failure("Failed to load main novel page for preflight.")
        
    soup = BeautifulSoup(html, "html.parser")
    
    # NovelBin stores chapters in an unordered list with id 'list-chapter' or by <li> elements containing chapter links
    # Let's find all links that look like chapter URLs
    chapter_links = []
    
    # Generally, chapter links are in 'ul.list-chapter li a'
    for a_tag in soup.select("ul.list-chapter li a"):
        href = a_tag.get("href")
        title = a_tag.get("title") or a_tag.get_text(strip=True)
        if href:
            chapter_links.append((title, href))
            
    logger.info(f"Found {len(chapter_links)} chapters in Table of Contents.")
    
    # Check local files to see what we already have
    existing_files = set()
    if os.path.exists(output_dir):
        existing_files = set(os.listdir(output_dir))
        
    # Find the next chapter to scrape
    for idx, (title, href) in enumerate(chapter_links):
        safe_name = sanitize_filename(title)
        filename = f"{idx+1:03d}-{safe_name}.md"
        
        if filename not in existing_files:
            return href, idx + 1  # Return next target URL and its index
            
    logger.info("All chapters are already downloaded!")
    return None, None

def parse_chapter(html):
    """
    Extracts the chapter title, the actual text, and the URL for the next chapter.
    """
    soup = BeautifulSoup(html, "html.parser")
    
    # 1. Extract Title
    title_tag = soup.find(class_="chr-title")
    title = title_tag.get_text(strip=True) if title_tag else "Unknown Chapter"
    
    # 2. Extract Content
    # NovelBin puts the text in <div id="chr-content">
    content_div = soup.find(id="chr-content")
    paragraphs = []
    
    if content_div:
        # Extract all <p> tags, strip out unnecessary spans or ads
        for p in content_div.find_all("p"):
            text = p.get_text(strip=True)
            if text:
                paragraphs.append(text)
                
    content_text = "\n\n".join(paragraphs)
    
    # 3. Find Next Chapter URL
    next_url = None
    next_btn = soup.find(id="next_chap")
    if next_btn and next_btn.get("href") and next_btn.get("href") != "#":
        next_url = next_btn.get("href")
        
    return title, content_text, next_url

# -----------------------------------------------------------------------------
# 4. MAIN LOOP & METRICS
# -----------------------------------------------------------------------------

def main():
    logger.info("=== Starting NovelBin Scraper Session ===")
    
    output_dir = CONFIG["output_dir"]
    os.makedirs(output_dir, exist_ok=True)
    
    current_url = CONFIG["start_chapter_url"]
    chapter_idx = 1
    
    # Preflight Check (Auto-Resume)
    if CONFIG["resume_scraping"]:
        logger.info("Auto-resume is enabled. Checking existing files...")
        resume_url, resume_idx = preflight_toc(CONFIG["novel_url"], output_dir)
        if resume_url:
            current_url = resume_url
            chapter_idx = resume_idx
            logger.info(f"Resuming scrape at chapter index {chapter_idx}: {current_url}")
        else:
            sys.exit(0)
    
    max_chapters = CONFIG["max_chapters"]
    chapters_scraped = 0
    total_time = 0.0
    
    while current_url:
        if max_chapters and chapters_scraped >= max_chapters:
            logger.info(f"Reached max_chapters limit ({max_chapters}). Stopping.")
            break
            
        logger.info(f"Fetching [{chapter_idx}]: {current_url}")
        start_time = time.time()
        
        # Download
        html = fetch_with_retry(current_url)
        if not html:
            break
            
        # Parse
        title, content, next_url = parse_chapter(html)
        
        # Save to Markdown
        safe_title = sanitize_filename(title)
        filename = f"{chapter_idx:03d}-{safe_title}.md"
        filepath = os.path.join(output_dir, filename)
        
        with open(filepath, "w", encoding="utf-8") as f:
            f.write(f"# {title}\n\n")
            f.write(content)
            
        # Timing Metrics
        end_time = time.time()
        elapsed = end_time - start_time
        total_time += elapsed
        chapters_scraped += 1
        avg_time = total_time / chapters_scraped
        
        logger.info(f"Saved: {filename} (Took: {elapsed:.2f}s, Session Avg: {avg_time:.2f}s)")
        
        # Setup for next iteration
        current_url = next_url
        if current_url:
            chapter_idx += 1
            # Polite scraping: sleep before next request (unless it's the very last one)
            sleep_time = random.uniform(CONFIG["sleep_settings"]["min_seconds"], CONFIG["sleep_settings"]["max_seconds"])
            logger.info(f"Sleeping for {sleep_time:.2f} seconds before next chapter...")
            time.sleep(sleep_time)
        else:
            logger.info("No 'Next Chapter' link found. Reached end of novel.")
            
    # Final Metrics Saving
    logger.info("=== Scrape Session Finished ===")
    metrics = {
        "timestamp": datetime.now().isoformat(),
        "total_chapters_scraped": chapters_scraped,
        "total_session_time_seconds": round(total_time, 2),
        "average_time_per_chapter": round(total_time / chapters_scraped, 2) if chapters_scraped > 0 else 0
    }
    metrics_file = f"logs/metrics_{datetime.now().strftime('%Y%m%d_%H%M%S')}.json"
    with open(metrics_file, "w", encoding="utf-8") as f:
        json.dump(metrics, f, indent=4)
    logger.info(f"Saved session metrics to {metrics_file}")

if __name__ == "__main__":
    main()
