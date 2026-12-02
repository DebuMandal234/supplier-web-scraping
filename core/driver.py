from selenium import webdriver
from selenium.webdriver.chrome.options import Options


def make_driver(headless: bool = False, block_images: bool = False):
    """Chrome driver. Selenium 4.6+ downloads the matching chromedriver automatically.
    block_images: the browser does not load photos (the scraper reads the photo links from the page anyway) -
    used for Flair, whose server blocks visitors that download many photos in a short time."""
    opts = Options()
    if block_images:
        opts.add_experimental_option("prefs", {"profile.managed_default_content_settings.images": 2})
    if headless:
        opts.add_argument("--headless=new")
    opts.add_argument("--window-size=1400,1000")
    opts.add_argument("--no-sandbox")
    opts.add_argument("--disable-dev-shm-usage")
    opts.add_argument("--disable-gpu")
    opts.add_argument("--lang=en-GB")
    opts.add_experimental_option("excludeSwitches", ["enable-automation"])
    driver = webdriver.Chrome(options=opts)
    driver.set_page_load_timeout(60)
    return driver
