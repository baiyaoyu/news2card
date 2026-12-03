# from news2card import store
# from pathlib import Path
import pytest
import json
import news_fetcher
from datetime import datetime
@pytest.fixture
def timeline():
    unique_news = []
    seen_titles = set()
    limit = 4
    all_news, special_columns = news_fetcher.fetch_news("zaobao", limit, False)
    for item in all_news:
            title_key = item['title'][:20]
            if title_key not in seen_titles:
                seen_titles.add(title_key)
                unique_news.append(item)
        
    # 按时间降序排序
    unique_news.sort(key=lambda x: x['time_obj'], reverse=True)
    source_counts = news_fetcher.defaultdict(int)
    for n in unique_news:
        source_counts[n['source']] += 1
    # 应用限制（多来源时均衡分配）
    if limit > 0:
            unique_news = news_fetcher.balance_sources(unique_news, limit)
    # 构建输出
    news_output = []
    for item in unique_news:
        output_item = {
            'title': item['title'],
            'time': item['time'],
            'source': item['source'],
            'url': item['url'],
            'is_hotspot': item['is_hotspot']
        }
        # 添加可选字段
        if 'is_free' in item:
            output_item['is_free'] = item['is_free']
        if 'free_duration' in item and item['free_duration']:
            output_item['free_duration'] = item['free_duration']
        if 'summary' in item:
            output_item['summary'] = item['summary']
        
        news_output.append(output_item)    
        
    generated_at = datetime.now().strftime('%Y-%m-%d %H:%M:%S')
    result = {
        'generated_at': generated_at,
        'hours': 4,
        'source': 'zaobao',
        'limit': limit,
        'cover_mode': 'crawl',
        'total': len(unique_news),
        'news': news_output,
        'timeline': news_fetcher.build_timeline(unique_news),
        'hotspot': news_fetcher.select_hotspot(unique_news, "crawl"),
        'source_counts': dict(),
        'ai_summary': None,
    }
    yield result

from news2card import store
import uuid
def test_save_timeline(timeline):
    cache = store.StageCache()
    cache.save_timeline(uuid.uuid1(), timeline=store.timeline_from_dict(timeline))

def test_get_timeline():
    cache = store.StageCache()
    result = cache.get_timeline(id="cc7d4aec-e18f-11f1-8000-000c2916d9b3")
    print(result)