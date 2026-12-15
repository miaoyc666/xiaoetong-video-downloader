#!/usr/bin/env python
# -*- coding: utf-8 -*-

"""m3u8 视频分片下载器。"""

import os
import time
import requests
import m3u8
from concurrent.futures import ThreadPoolExecutor, as_completed
from typing import List, Tuple
from m3u8.model import SegmentList, Segment, find_key

from ..models.config import XiaoetConfig
from ..models.video import VideoResource, VideoMetadata, DownloadResult, DownloadStatus
from ..utils.file_utils import FileUtils
from ..utils.logger import logger


class VideoDownloader:
    """视频下载器"""

    def __init__(self, config: XiaoetConfig):
        """初始化下载器"""
        self.config = config
        self.session = requests.Session()
        self.session.headers.update({
            'User-Agent': ('Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 '
                           '(KHTML, like Gecko) Chrome/159.0.0.0 Safari/537.36'),
            'Referer': f'https://{config.app_id}.h5.xiaoeknow.com/'
        })
        self.concurrency = max(1, int(getattr(config, 'concurrency', 8)))

    def download_m3u8_video(self, resource: VideoResource, play_url: str,
                            download_dir: str, nocache: bool = False) -> DownloadResult:
        """下载 m3u8 视频并生成本地 playlist。"""
        if not play_url:
            return DownloadResult(resource, False, "无效的播放地址")

        resource_dir = os.path.join(download_dir, resource.resource_id)
        FileUtils.ensure_dir(resource_dir)

        try:
            resource.download_status = DownloadStatus.DOWNLOADING
            logger.info(f"开始下载视频: {resource.title}")

            response = self.session.get(play_url, timeout=30)
            if response.status_code != 200:
                return DownloadResult(resource, False, f"获取m3u8内容失败: HTTP {response.status_code}")

            try:
                media = m3u8.loads(response.text)
            except Exception as e:
                return DownloadResult(resource, False, f"解析m3u8内容失败: {str(e)}")

            raw_segments = media.data.get('segments') or []
            if not raw_segments:
                return DownloadResult(resource, False, "m3u8文件中没有找到视频片段")

            url_prefix = self._get_url_prefix(play_url)
            total_segments = len(raw_segments)
            logger.info(f"总计 {total_segments} 个视频片段，并发数 {self.concurrency}")

            # 构造下载任务（已缓存的片段直接跳过）
            tasks: List[Tuple[int, dict, str]] = []
            cached = 0
            for index, segment in enumerate(raw_segments):
                ts_file = os.path.join(resource_dir, f'v_{index}.ts')
                if not nocache and os.path.exists(ts_file) and FileUtils.get_file_size(ts_file) > 0:
                    cached += 1
                else:
                    tasks.append((index, segment, ts_file))

            logger.info(f"已缓存 {cached} 个片段，待下载 {len(tasks)} 个")

            # 并发下载分片
            failed_indices = set()
            if tasks:
                with ThreadPoolExecutor(max_workers=self.concurrency) as executor:
                    futures = {
                        executor.submit(self._download_segment, segment, ts_file,
                                        url_prefix, index + 1, total_segments): index
                        for index, segment, ts_file in tasks
                    }
                    for future in as_completed(futures):
                        index = futures[future]
                        try:
                            if not future.result():
                                failed_indices.add(index)
                        except Exception as e:
                            logger.error(f"[{index + 1}/{total_segments}] 分片任务异常: {str(e)}")
                            failed_indices.add(index)

            # 按原始顺序重建本地 playlist（保持 EXT-X-KEY 等标签）
            segments = SegmentList()
            for index, segment in enumerate(raw_segments):
                segment['uri'] = f'v_{index}.ts'
                segments.append(Segment(base_uri=None,
                                        keyobject=find_key(segment.get('key', {}), media.keys),
                                        **segment))

            m3u8_file = os.path.join(resource_dir, 'video.m3u8')
            media.segments = segments
            playlist = self._localize_keys(media, resource_dir)
            with open(m3u8_file, 'w', encoding='utf8') as f:
                f.write(playlist)

            downloaded_segments = total_segments - len(failed_indices)
            complete = not failed_indices
            metadata = VideoMetadata(
                title=resource.title,
                complete=complete,
                total_segments=total_segments,
                downloaded_segments=downloaded_segments
            )
            FileUtils.save_json(metadata.to_dict(), os.path.join(resource_dir, 'metadata.json'))

            resource.download_status = DownloadStatus.COMPLETED if complete else DownloadStatus.FAILED

            if complete:
                logger.info(f"视频下载完成: {resource.title}")
                return DownloadResult(resource, True, "下载完成", resource_dir)
            logger.warning(f"视频下载不完整: {resource.title} ({downloaded_segments}/{total_segments})")
            return DownloadResult(resource, False, f"下载不完整 ({downloaded_segments}/{total_segments})")

        except Exception as e:
            resource.download_status = DownloadStatus.FAILED
            logger.error(f"下载视频时发生错误: {str(e)}")
            return DownloadResult(resource, False, f"下载失败: {str(e)}")

    @staticmethod
    def _get_url_prefix(play_url: str) -> str:
        """获取URL前缀"""
        if 'v.f230' in play_url:
            return play_url.split('v.f230')[0]
        return play_url.rsplit('/', 1)[0] + '/'

    def _localize_keys(self, media, resource_dir: str) -> str:
        """把远程 AES-128 密钥下载到本地并改写 playlist 的 URI。

        本机存在 HTTP_PROXY 时，ffmpeg 通过 httpproxy 协议请求密钥会被
        -protocol_whitelist 拦截，导致合并失败。改为本地文件后合并全程离线。
        """
        content = media.dumps()
        for index, key in enumerate(media.keys or []):
            uri = getattr(key, 'uri', None)
            if not uri or not uri.startswith('http'):
                continue
            key_file = f'key_{index}.bin'
            key_path = os.path.join(resource_dir, key_file)
            if not (os.path.exists(key_path) and FileUtils.get_file_size(key_path) > 0):
                response = self.session.get(uri, timeout=30)
                if response.status_code != 200 or not response.content:
                    raise Exception(f"获取解密密钥失败: HTTP {response.status_code}")
                with open(key_path, 'wb') as f:
                    f.write(response.content)
                logger.info(f"已保存解密密钥: {key_file} ({len(response.content)} bytes)")
            content = content.replace(f'URI="{uri}"', f'URI="{key_file}"')
            content = content.replace(f'URI={uri}', f'URI={key_file}')
        return content

    def _download_segment(self, segment: dict, ts_file: str, url_prefix: str,
                          current: int, total: int, max_retries: int = 3) -> bool:
        """下载单个视频片段（含重试）。"""
        segment_url = segment.get('uri')
        if not segment_url:
            return False
        if not segment_url.startswith('http'):
            segment_url = url_prefix + segment_url

        retry_count = 0
        while retry_count < max_retries:
            try:
                response = self.session.get(segment_url, timeout=30)
                if response.status_code == 200 and response.content:
                    temp_file = f'{ts_file}.tmp'
                    with open(temp_file, 'wb') as f:
                        f.write(response.content)
                    os.replace(temp_file, ts_file)
                    return True
                logger.warning(f"[{current}/{total}] 下载失败: HTTP {response.status_code}")
                retry_count += 1
            except requests.exceptions.RequestException as e:
                logger.warning(f"[{current}/{total}] 下载出错: {str(e)}")
                retry_count += 1
                if retry_count < max_retries:
                    time.sleep(1)
        logger.error(f"[{current}/{total}] 达到最大重试次数，下载失败")
        return False
