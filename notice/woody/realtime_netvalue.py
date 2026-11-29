import time  # Added for cache timestamp handling
import requests
from bs4 import BeautifulSoup  # Added for HTML parsing

# Cache variables
cached_data = None
last_fetch_time = None

def fetch_and_merge_data(urls, cache_duration=600):
    global cached_data, last_fetch_time
    
    # Check if cache is valid
    current_time = time.time()
    if cached_data and (current_time - last_fetch_time < cache_duration):
        return cached_data  # Return cached data if still valid

    merged_data = {}
    for url in urls:
        # 🔴 2026-11-24 修复：原来只捕获 ReadTimeout，ConnectionError / HTTPError /
        # 解析异常 / float() 的 ValueError 任一发生都会冒出去，令整个 woody 取数
        # 失败、全部回退集思录残缺样本（曾导致日报只剩 2 只、均值 -66.875%）。
        # 改为：每个 URL 独立容错，单行解析失败只跳过该行，绝不影响其他源。
        try:
            resp = requests.get(url, headers={"User-Agent": "Mozilla/5.0"}, timeout=15)
            resp.raise_for_status()
            resp.encoding = resp.apparent_encoding

            soup = BeautifulSoup(resp.text, 'html.parser')
            table = soup.find('table', id='estimationtable')
            if not table:
                print(f"[warn] woody {url}: 未找到 estimationtable，跳过")
                continue
            rows = table.find_all('tr')[1:]  # Skip header row
            for row in rows:
                cells = row.find_all('td')
                if not cells:
                    continue
                try:
                    code = cells[0].get_text(strip=True)[2:]  # Remove first two letters (SH/SZ)
                    if not code:
                        continue
                    # 表头 8 列（含实时EST），数据行可能是 8 cell（有实时溢价，取 cells[-1]）
                    # 或 6 cell（无实时EST，cells[-1] 是参考溢价，作为最佳可用值）。
                    premium_text = cells[-1].get_text(strip=True).rstrip('%')
                    if premium_text == '':
                        # 空值时回退到倒数第 3 列（官方/参考溢价）
                        premium_text = cells[-3].get_text(strip=True).rstrip('%')
                    if not premium_text:
                        continue
                    merged_data[code] = round(float(premium_text) / 100, 3)
                except (ValueError, IndexError):
                    # 单行字段异常（空值/非数字）只跳过该行，不影响整表
                    continue
        except requests.exceptions.ReadTimeout:
            print(f"[warn] woody {url} timed out. Skipping...")
            continue
        except Exception as e:
            # 网络/HTTP/解析等任何其他异常：跳过该源，继续其他源
            print(f"[warn] woody {url} 取数失败（已跳过）: {type(e).__name__}: {e}")
            continue

    # Update cache
    cached_data = merged_data
    last_fetch_time = current_time
    # print(merged_data)
    return merged_data

def get_merged_data(cache_duration=600):
    urls = [
        "https://palmmicro.com/woody/res/qdiimixcn.php",
        "https://palmmicro.com/woody/res/chinafuturecn.php",
        "https://palmmicro.com/woody/res/chinaindexcn.php",
        "https://palmmicro.com/woody/res/qdiihkcn.php",
        "https://palmmicro.com/woody/res/qdiijpcn.php",
        "https://palmmicro.com/woody/res/qdiieucn.php",
        "https://palmmicro.com/woody/res/qdiicn.php"
    ]
    return fetch_and_merge_data(urls, cache_duration)


# Entry point
if __name__ == "__main__":
    print(get_merged_data())