#!/usr/bin/env python
# -*- coding: utf-8 -*-

"""小鹅通 API 客户端。

支持两类课程结构：
1. 普通专栏 (column)  -> xe.course.business.column.items.get/2.0.0
2. 大专栏 (big_column / topic) -> xe.course.business.topic.items.get/2.0.0
   大专栏下挂若干子专栏，需要展开子专栏后才能拿到视频资源。
"""

import json
import requests
from typing import Dict, List, Tuple, Optional, Any

from ..models.config import XiaoetConfig
from ..utils.logger import logger


class XiaoetAPIClient:
    """小鹅通API客户端"""

    # API URL模板
    HOST_TEMPLATE = "https://{0}.h5.xiaoeknow.com/"
    GET_COLUMN_ITEMS_URL = "xe.course.business.column.items.get/2.0.0"
    GET_TOPIC_ITEMS_URL = "xe.course.business.topic.items.get/2.0.0"
    GET_TOPIC_BASE_INFO_URL = "xe.course.business.topic.base_info.get/2.0.0"
    GET_VIDEO_DETAILS_INFO_URL = "xe.course.business.video.detail_info.get/2.0.0"
    GET_MICRO_NAVIGATION_URL = "xe.micro_page.navigation.get/1.0.0"
    GET_PLAY_URL = "xe.material-center.play/getPlayUrl"

    # 资源类型：3=视频/音频单品，6=专栏
    RESOURCE_TYPE_COLUMN = 6

    def __init__(self, config: XiaoetConfig):
        """初始化API客户端"""
        self.config = config
        self.base_url = self.HOST_TEMPLATE.format(config.app_id)
        self.session = requests.Session()
        self.session.headers.update({
            'User-Agent': ('Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 '
                           '(KHTML, like Gecko) Chrome/159.0.0.0 Safari/537.36'),
            'Referer': self.base_url,
            'cookie': config.cookie,
        })

    # ------------------------------------------------------------------ #
    # 基础请求
    # ------------------------------------------------------------------ #
    def _headers(self, content_type: Optional[str] = None) -> Dict[str, str]:
        headers = {'cookie': self.config.cookie}
        if content_type:
            headers['Content-Type'] = content_type
        return headers

    def _request(self, path: str, payload: Any, as_json: bool = False) -> Dict[str, Any]:
        """发起 POST 请求并校验业务返回码，返回 data 字段。"""
        url = self.base_url + path
        try:
            if as_json:
                response = self.session.post(
                    url, headers=self._headers('application/json'),
                    data=json.dumps(payload, ensure_ascii=False), timeout=30
                )
            else:
                response = self.session.post(url, headers=self._headers(), data=payload, timeout=30)
            response.raise_for_status()
            result = response.json()
        except requests.RequestException as e:
            raise Exception(f"请求 {path} 失败: {str(e)}")
        except (ValueError, json.JSONDecodeError) as e:
            raise Exception(f"解析 {path} 响应失败: {str(e)}")

        code = result.get('code')
        if code not in (0, '0', 200):
            raise Exception(f"{path} 返回错误: code={code}, msg={result.get('msg')}")

        data = result.get('data')
        if data is None:
            return {}
        if isinstance(data, list):
            # 部分接口异常时返回空数组
            return {}
        return data

    def _form_payload(self, params: Dict[str, Any]) -> Dict[str, str]:
        """把参数打包成小鹅通 form 接口约定的 bizData[...] 形式。"""
        return {f'bizData[{k}]': str(v) for k, v in params.items() if v is not None}

    def _paged(self, path: str, params: Dict[str, Any], page_size: int = 100,
               max_pages: int = 100) -> List[Dict[str, Any]]:
        """通用分页拉取，返回 list 元素集合。"""
        items: List[Dict[str, Any]] = []
        for page in range(1, max_pages + 1):
            payload = self._form_payload({
                **params, 'page_index': page, 'page_size': page_size
            })
            data = self._request(path, payload)
            batch = data.get('list') or []
            items.extend(batch)
            total = data.get('total')
            if not batch or len(batch) < page_size or (total is not None and len(items) >= total):
                break
        return items

    # ------------------------------------------------------------------ #
    # 课程目录
    # ------------------------------------------------------------------ #
    def get_micro_navigation_info(self) -> Dict[str, Any]:
        """获取微页面导航信息（用于拿 user_id）"""
        payload = {
            "app_id": self.config.app_id,
            "agent_type": 1,
            "app_version": 0
        }
        return self._request(self.GET_MICRO_NAVIGATION_URL, payload, as_json=True)

    def get_topic_base_info(self, column_id: str) -> Dict[str, Any]:
        """获取大专栏基础信息；普通专栏会返回业务错误，调用方需容错。"""
        try:
            return self._request(self.GET_TOPIC_BASE_INFO_URL,
                                 self._form_payload({'column_id': column_id}))
        except Exception as e:
            logger.debug(f"获取大专栏基础信息失败（可能并非大专栏）: {str(e)}")
            return {}

    def get_topic_items(self, column_id: str, page_size: int = 100) -> List[Dict[str, Any]]:
        """获取大专栏下的子专栏列表；普通专栏返回空列表。"""
        try:
            return self._paged(self.GET_TOPIC_ITEMS_URL,
                               {'column_id': column_id}, page_size=page_size)
        except Exception as e:
            logger.debug(f"获取大专栏目录失败（可能并非大专栏）: {str(e)}")
            return []

    def get_column_items(self, column_id: str, page_index: int = 1,
                         page_size: int = 100, sort: str = 'asc') -> List[Tuple[str, str]]:
        """获取专栏下的视频资源列表（自动翻页，避免只取前 100 条）。"""
        if page_index != 1 or page_size != 100:
            data = self._request(self.GET_COLUMN_ITEMS_URL, self._form_payload({
                'column_id': column_id, 'page_index': page_index,
                'page_size': page_size, 'sort': sort
            }))
            items = data.get('list') or []
        else:
            items = self._paged(self.GET_COLUMN_ITEMS_URL,
                                {'column_id': column_id, 'sort': sort}, page_size=page_size)
        return [(item.get('resource_id'), item.get('resource_title'))
                for item in items if item.get('resource_id')]

    # ------------------------------------------------------------------ #
    # 播放信息
    # ------------------------------------------------------------------ #
    def get_video_detail_info(self, resource_id: str,
                              product_id: Optional[str] = None) -> Dict[str, Any]:
        """获取视频详情信息（含 play_sign）。

        product_id 传该视频所属的子专栏 ID 最稳妥；未指定时用配置中的课程 ID。
        """
        data = self._request(self.GET_VIDEO_DETAILS_INFO_URL, self._form_payload({
            'resource_id': resource_id,
            'product_id': product_id or self.config.product_id,
            'opr_sys': 'MacIntel'
        }))
        return data.get('video_info') or {}

    def get_play_url(self, user_id: str, play_sign: str) -> Dict[str, Any]:
        """获取播放URL列表"""
        payload = {
            "org_app_id": self.config.app_id,
            "app_id": self.config.app_id,
            "user_id": user_id,
            "play_sign": [play_sign],
            "play_line": "A",
            "opr_sys": "MacIntel"
        }
        data = self._request(self.GET_PLAY_URL, payload, as_json=True)
        return (data.get(play_sign) or {}).get('play_list') or {}

    def get_best_quality_url(self, play_list_dict: Dict[str, Any]) -> Tuple[Optional[str], Optional[str]]:
        """获取最佳质量的播放URL"""
        quality_order = ['1080p_hls', '720p_hls', '480p_hls', '360p_hls']
        for quality in quality_order:
            info = play_list_dict.get(quality) or {}
            if info.get('play_url'):
                return info['play_url'], quality
        return None, None
