#!/usr/bin/env python
# -*- coding: utf-8 -*-

"""下载管理器：负责课程目录解析、任务编排与结果汇总。"""

import os
from typing import List, Dict, Optional

from ..models.config import XiaoetConfig
from ..models.video import VideoResource, DownloadResult, ResourceType
from ..api.client import XiaoetAPIClient
from ..core.downloader import VideoDownloader
from ..core.transcoder import VideoTranscoder
from ..utils.file_utils import FileUtils
from ..utils.logger import logger


class XiaoetDownloadManager:
    """小鹅通下载管理器"""

    def __init__(self, config: XiaoetConfig):
        """初始化下载管理器"""
        self.config = config
        self.api_client = XiaoetAPIClient(config)
        self.downloader = VideoDownloader(config)
        self.transcoder = VideoTranscoder(config.download_dir)

        # 确保下载目录存在
        FileUtils.ensure_dir(config.download_dir)

    # ------------------------------------------------------------------ #
    # 课程目录
    # ------------------------------------------------------------------ #
    def collect_resources(self) -> List[VideoResource]:
        """解析课程目录，返回有序的视频资源列表。

        自动识别两种结构：
        - 大专栏 (big_column/topic)：先取子专栏，再展开每个子专栏的视频；
        - 普通专栏 (column)：直接取专栏下的视频。
        """
        product_id = self.config.product_id
        topic_items = self.api_client.get_topic_items(product_id)
        sub_columns = [i for i in topic_items
                       if i.get('resource_type') == XiaoetAPIClient.RESOURCE_TYPE_COLUMN
                       and i.get('resource_id')]

        resources: List[VideoResource] = []
        if sub_columns:
            base_info = self.api_client.get_topic_base_info(product_id)
            course_title = base_info.get('title') or '大专栏'
            logger.info(f"识别为大专栏: {course_title}，共 {len(sub_columns)} 个子专栏")
            for sub in sub_columns:
                sub_id = sub['resource_id']
                sub_title = sub.get('resource_title') or sub_id
                logger.info(f"展开子专栏: {sub_title} ({sub_id})")
                for rid, title in self.api_client.get_column_items(sub_id, sort='desc'):
                    resources.append(self._make_resource(rid, title, sub_id))
        else:
            for rid, title in self.api_client.get_column_items(product_id, sort='desc'):
                resources.append(self._make_resource(rid, title, product_id))

        # 可选序号前缀：保证跨子专栏合并后仍按课程顺序排列、且避免重名覆盖
        if getattr(self.config, 'number_prefix', False):
            width = max(2, len(str(len(resources))))
            for index, resource in enumerate(resources, 1):
                resource.title = f"{index:0{width}d} {resource.title}"

        logger.info(f"共解析到 {len(resources)} 个视频资源")
        return resources

    @staticmethod
    def _make_resource(resource_id: str, title: str, product_id: str) -> VideoResource:
        return VideoResource(
            resource_id=resource_id,
            title=title,
            resource_type=ResourceType.VIDEO if resource_id.startswith('v_') else ResourceType.AUDIO,
            product_id=product_id
        )

    def list_course(self) -> List[VideoResource]:
        """仅列出课程目录，不下载。"""
        resources = self.collect_resources()
        logger.info("\n" + "=" * 50)
        logger.info("课程目录:")
        for index, resource in enumerate(resources, 1):
            logger.info(f"  {index:2d}. {resource.title}  [{resource.resource_id}]")
        logger.info("=" * 50)
        return resources

    # ------------------------------------------------------------------ #
    # 下载
    # ------------------------------------------------------------------ #
    def download_course(self, nocache: bool = False, auto_transcode: bool = True) -> Dict[str, List[DownloadResult]]:
        """下载整个课程"""
        results = {'success': [], 'failed': []}
        try:
            user_id = self._get_user_id()
            if not user_id:
                logger.error("无法获取用户ID，请检查 cookie 是否仍然有效")
                return results

            resources = self.collect_resources()
            if not resources:
                logger.warning("未找到课程资源")
                return results

            for index, resource in enumerate(resources, 1):
                try:
                    logger.info(f"[{index}/{len(resources)}] 处理视频: {resource.title} ({resource.resource_id})")

                    if resource.resource_type != ResourceType.VIDEO:
                        logger.info(f"跳过非视频资源: {resource.title}")
                        continue

                    play_url = self._get_play_url(resource, user_id)
                    if not play_url:
                        results['failed'].append(DownloadResult(resource, False, "无法获取播放地址"))
                        continue

                    download_result = self.downloader.download_m3u8_video(
                        resource, play_url, self.config.download_dir, nocache
                    )

                    if download_result.success and auto_transcode:
                        transcode_result = self.transcoder.transcode_video(resource)
                        (results['success'] if transcode_result.success else results['failed']).append(transcode_result)
                    elif download_result.success:
                        results['success'].append(download_result)
                    else:
                        results['failed'].append(download_result)

                except Exception as e:
                    error_msg = f"处理视频 {resource.title} 时出错: {str(e)}"
                    logger.error(error_msg)
                    results['failed'].append(DownloadResult(resource, False, error_msg))

            self._print_summary(results)
        except Exception as e:
            logger.error(f"下载课程时发生错误: {str(e)}")

        return results

    def download_single_video(self, resource_id: str, nocache: bool = False,
                              auto_transcode: bool = True) -> DownloadResult:
        """下载单个视频"""
        try:
            user_id = self._get_user_id()
            if not user_id:
                return DownloadResult(VideoResource(resource_id, "未知"), False, "无法获取用户ID")

            # 尽量从课程目录里找到该资源的标题与所属专栏
            resource = VideoResource(resource_id=resource_id, title="未知",
                                     resource_type=ResourceType.VIDEO)
            try:
                for item in self.collect_resources():
                    if item.resource_id == resource_id:
                        resource = item
                        break
            except Exception:
                pass

            play_url = self._get_play_url(resource, user_id)
            if not play_url:
                return DownloadResult(resource, False, "无法获取播放地址")

            download_result = self.downloader.download_m3u8_video(
                resource, play_url, self.config.download_dir, nocache
            )

            if download_result.success and auto_transcode:
                return self.transcoder.transcode_video(resource)
            return download_result

        except Exception as e:
            error_msg = f"下载视频 {resource_id} 时出错: {str(e)}"
            logger.error(error_msg)
            return DownloadResult(VideoResource(resource_id, "未知"), False, error_msg)

    # ------------------------------------------------------------------ #
    # 内部方法
    # ------------------------------------------------------------------ #
    def _get_user_id(self) -> Optional[str]:
        navigation_info = self.api_client.get_micro_navigation_info()
        return navigation_info.get('user_id') if navigation_info else None

    def _get_play_url(self, resource: VideoResource, user_id: str) -> Optional[str]:
        """获取播放URL"""
        try:
            video_details = self.api_client.get_video_detail_info(
                resource.resource_id, resource.product_id
            )
            play_sign = video_details.get('play_sign')
            if not play_sign:
                logger.warning(f"无法获取视频 {resource.title} 的播放标识（可能无权限或 cookie 失效）")
                return None

            resource.play_sign = play_sign
            play_list_dict = self.api_client.get_play_url(user_id, play_sign)
            play_url, quality = self.api_client.get_best_quality_url(play_list_dict)

            if play_url:
                logger.info(f"获取到 {quality} 播放地址")
                resource.play_url = play_url
                return play_url

            logger.warning(f"无法获取视频 {resource.title} 的播放地址")
            return None
        except Exception as e:
            logger.error(f"获取播放URL时出错: {str(e)}")
            return None

    def _print_summary(self, results: Dict[str, List[DownloadResult]]) -> None:
        """打印处理结果摘要"""
        total = len(results['success']) + len(results['failed'])
        success_count = len(results['success'])
        failed_count = len(results['failed'])

        logger.info("\n" + "=" * 50)
        logger.info("处理完成:")
        logger.info(f"成功: {success_count}/{total}")
        logger.info(f"失败: {failed_count}/{total}")

        if results['failed']:
            logger.info("\n失败的视频:")
            for result in results['failed']:
                logger.error(f"- {result.resource.title} ({result.resource.resource_id}): {result.message}")

        if results['success']:
            logger.info("\n成功的视频:")
            for result in results['success']:
                logger.info(f"+ {result.resource.title}")

        logger.info("=" * 50)

    def check_environment(self) -> bool:
        """检查运行环境"""
        logger.info("检查运行环境...")

        try:
            self.config.validate()
            logger.info("✓ 配置验证通过")
        except ValueError as e:
            logger.error(f"✗ 配置验证失败: {str(e)}")
            return False

        if self.transcoder.check_ffmpeg_availability():
            logger.info("✓ ffmpeg 可用")
        else:
            logger.warning("⚠ ffmpeg 不可用，将无法进行视频转码")

        try:
            FileUtils.ensure_dir(self.config.download_dir)
            logger.info(f"✓ 下载目录已准备: {self.config.download_dir}")
        except Exception as e:
            logger.error(f"✗ 无法创建下载目录: {str(e)}")
            return False

        return True
