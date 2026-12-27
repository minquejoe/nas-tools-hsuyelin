import datetime
import json
from threading import Lock

import log
from app.conf import SystemConfig
from app.downloader import Downloader
from app.filter import Filter
from app.helper import DbHelper, MetaHelper
from app.indexer import Indexer
from app.media import Media, DouBan
from app.media.meta import MetaInfo
from app.message import Message
from app.plugins import EventManager
from app.searcher import Searcher
from app.sites import Sites
from app.utils import ExceptionUtils
from app.utils.commons import singleton
from app.utils.types import MediaType, SearchType, EventType, SystemConfigKey, RssType
from web.backend.web_utils import WebUtils
from config import Config

lock = Lock()

# 【只追新不补旧】媒体库中缺失但播出时间超过该天数的旧集，不再重新下载
RSS_NEW_EPISODE_DAYS = 14
# 【只追新不补旧】单轮最多补下的集数（防止TMDB季信息查询失败或季号识别异常时一次性下载整季）
RSS_NEW_EPISODE_MAX_BATCH = 3


@singleton
class Subscribe:
    dbhelper = None
    metahelper = None
    searcher = None
    message = None
    media = None
    downloader = None
    sites = None
    douban = None
    filter = None
    eventmanager = None
    indexer = None
    # 每个订阅本轮计算出的进度：{rssid: {"downloaded": 已处理到的集号, "lack": 尚未处理到的集}}
    # 必须按订阅ID区分：RSS和订阅搜索共用本单例，用全局变量会把上一部剧的进度写到另一部剧上
    _subscribe_progress = None

    def __init__(self):
        self.init_config()

    def init_config(self):
        self._subscribe_progress = {}
        self.dbhelper = DbHelper()
        self.metahelper = MetaHelper()
        self.searcher = Searcher()
        self.message = Message()
        self.media = Media()
        self.downloader = Downloader()
        self.sites = Sites()
        self.douban = DouBan()
        self.indexer = Indexer()
        self.filter = Filter()
        self.eventmanager = EventManager()

    @property
    def default_rss_setting_tv(self):
        return SystemConfig().get(SystemConfigKey.DefaultRssSettingTV) or {}

    @property
    def default_rss_setting_mov(self):
        return SystemConfig().get(SystemConfigKey.DefaultRssSettingMOV) or {}

    def add_rss_subscribe(self, mtype, name, year,
                          channel=None,
                          keyword=None,
                          season=None,
                          fuzzy_match=False,
                          mediaid=None,
                          rss_sites=None,
                          search_sites=None,
                          over_edition=False,
                          filter_restype=None,
                          filter_pix=None,
                          filter_team=None,
                          filter_rule=None,
                          filter_include=None,
                          filter_exclude=None,
                          save_path=None,
                          download_setting=None,
                          total_ep=None,
                          current_ep=None,
                          state="D",
                          rssid=None,
                          in_from=None,
                          user_name=None):
        """
        添加电影、电视剧订阅
        :param mtype: 类型，电影、电视剧、动漫
        :param name: 标题
        :param year: 年份，如要是剧集需要是首播年份
        :param channel: 自动或手动
        :param keyword: 自定义搜索词
        :param season: 第几季，数字
        :param fuzzy_match: 是否模糊匹配
        :param mediaid: 媒体ID，DB:/BG:/TMDBID
        :param rss_sites: 订阅站点列表，为空则表示全部站点
        :param search_sites: 搜索站点列表，为空则表示全部站点
        :param over_edition: 是否选版
        :param filter_restype: 质量过滤
        :param filter_pix: 分辨率过滤
        :param filter_team: 制作组/字幕组过滤
        :param filter_rule: 关键字过滤
        :param filter_include: 包含关键字
        :param filter_exclude: 排除关键字
        :param save_path: 保存路径
        :param download_setting: 下载设置
        :param state: 添加订阅时的状态
        :param rssid: 修改订阅时传入
        :param total_ep: 总集数
        :param current_ep: 开始订阅集数
        :param in_from: 来源
        :param user_name: 用户名
        :return: 错误码：0 代表成功，错误信息
        """
        if not name:
            return -1, "标题或类型有误", None
        year = int(year) if str(year).isdigit() else ""
        rss_sites = rss_sites or []
        if isinstance(rss_sites, str):
            rss_sites = rss_sites.split(",")
        search_sites = search_sites or []
        if isinstance(search_sites, str):
            search_sites = search_sites.split(",")
        over_edition = 1 if over_edition else 0
        filter_rule = int(filter_rule) if str(filter_rule).isdigit() else None
        total_ep = int(total_ep) if str(total_ep).isdigit() else None
        current_ep = int(current_ep) if str(current_ep).isdigit() else None
        download_setting = int(download_setting) if str(download_setting).replace("-", "").isdigit() else ""
        fuzzy_match = True if fuzzy_match else False
        if channel == RssType.Auto:
            default_rss_setting = self.default_rss_setting_tv if mtype == MediaType.TV else self.default_rss_setting_mov
            if default_rss_setting:
                default_restype = default_rss_setting.get('restype')
                default_pix = default_rss_setting.get('pix')
                default_team = default_rss_setting.get('team')
                default_rule = default_rss_setting.get('rule')
                default_include = default_rss_setting.get('include')
                default_exclude = default_rss_setting.get('exclude')
                default_download_setting = default_rss_setting.get('download_setting')
                default_over_edition = default_rss_setting.get('over_edition')
                default_rss_sites = default_rss_setting.get('rss_sites')
                default_search_sites = default_rss_setting.get('search_sites')
                if not filter_restype and default_restype:
                    filter_restype = default_restype
                if not filter_pix and default_pix:
                    filter_pix = default_pix
                if not filter_team and default_team:
                    filter_team = default_team
                if not filter_rule and default_rule:
                    filter_rule = int(default_rule) if str(default_rule).isdigit() else None
                if not filter_include and default_include:
                    filter_include = default_include
                if not filter_exclude and default_exclude:
                    filter_exclude = default_exclude
                if not over_edition and default_over_edition:
                    over_edition = 1 if default_over_edition == "1" else 0
                if not download_setting and default_download_setting:
                    download_setting = int(default_download_setting) \
                        if str(default_download_setting).replace("-", "").isdigit() else ""
                if not rss_sites and default_rss_sites:
                    rss_sites = default_rss_sites
                if not search_sites and default_search_sites:
                    search_sites = default_search_sites
        # 搜索媒体信息
        if not fuzzy_match:
            # 根据TMDBID查询，从推荐加订阅的情况
            if mediaid:
                # 根据ID查询
                media_info = WebUtils.get_mediainfo_from_id(mtype=mtype, mediaid=mediaid, wait=True)
                if not season and media_info:
                    season = media_info.begin_season
            else:
                # 根据名称和年份查询
                if season:
                    title = "%s %s 第%s季".strip() % (name, year, season)
                else:
                    title = "%s %s".strip() % (name, year)
                media_info = self.media.get_media_info(title=title,
                                                       mtype=mtype,
                                                       strict=True if year else False,
                                                       cache=False)
            # 检查TMDB信息
            if not media_info or not media_info.tmdb_info:
                return 1, "无法TMDB查询到媒体信息", None
            # 添加订阅
            if media_info.type != MediaType.MOVIE:
                # 电视剧
                # 豆瓣来的电视剧且没有季数时，设为第一季
                if not season and str(mediaid).startswith("DB:"):
                    season = 1
                if season:
                    total_episode = self.media.get_tmdb_season_episodes_num(tv_info=media_info.tmdb_info,
                                                                            season=int(season))
                else:
                    # 查询季及集信息
                    total_seasoninfo = self.media.get_tmdb_tv_seasons(tv_info=media_info.tmdb_info)
                    if not total_seasoninfo:
                        return 2, "获取剧集信息失败", media_info
                    # 按季号降序排序
                    total_seasoninfo = sorted(total_seasoninfo,
                                              key=lambda x: x.get("season_number"),
                                              reverse=True)
                    # 取最新季
                    season = total_seasoninfo[0].get("season_number")
                    total_episode = total_seasoninfo[0].get("episode_count")
                if not total_episode:
                    return 3, "第%s季获取剧集数失败，请确认该季是否存在" % season, media_info
                media_info.begin_season = int(season)
                media_info.total_episodes = total_episode
                if total_ep:
                    total = total_ep
                else:
                    total = media_info.total_episodes
                if current_ep:
                    lack = total - current_ep - 1
                else:
                    lack = total
                if rssid:
                    # 编辑订阅：先校验新的订阅信息是否与其它订阅冲突，
                    # 避免删除旧订阅后插入失败导致订阅丢失
                    season_str = media_info.get_season_string()
                    if self.dbhelper.is_exists_rss_tv_except_rssid(title=media_info.title,
                                                                   year=media_info.year,
                                                                   season=season_str,
                                                                   rssid=rssid):
                        return 9, "订阅已存在", media_info
                    self.delete_subscribe(mtype=MediaType.TV, rssid=rssid)
                code = self.dbhelper.insert_rss_tv(media_info=media_info,
                                                   total=total,
                                                   lack=lack,
                                                   state=state,
                                                   rss_sites=rss_sites,
                                                   search_sites=search_sites,
                                                   over_edition=over_edition,
                                                   filter_restype=filter_restype,
                                                   filter_pix=filter_pix,
                                                   filter_team=filter_team,
                                                   filter_rule=filter_rule,
                                                   filter_include=filter_include,
                                                   filter_exclude=filter_exclude,
                                                   save_path=save_path,
                                                   download_setting=download_setting,
                                                   total_ep=total_ep,
                                                   current_ep=current_ep,
                                                   fuzzy_match=0,
                                                   desc=media_info.overview,
                                                   note=self.gen_rss_note(media_info),
                                                   keyword=keyword)
                if code is False or code is None:
                    # 数据库写入异常，视为失败
                    code = -1
            else:
                # 电影
                if rssid:
                    # 编辑订阅：先校验是否与其它订阅冲突
                    if self.dbhelper.is_exists_rss_movie_except_rssid(title=media_info.title,
                                                                      year=media_info.year,
                                                                      rssid=rssid):
                        return 9, "订阅已存在", media_info
                    self.delete_subscribe(mtype=MediaType.MOVIE, rssid=rssid)
                code = self.dbhelper.insert_rss_movie(media_info=media_info,
                                                      state=state,
                                                      rss_sites=rss_sites,
                                                      search_sites=search_sites,
                                                      over_edition=over_edition,
                                                      filter_restype=filter_restype,
                                                      filter_pix=filter_pix,
                                                      filter_team=filter_team,
                                                      filter_rule=filter_rule,
                                                      filter_include=filter_include,
                                                      filter_exclude=filter_exclude,
                                                      save_path=save_path,
                                                      download_setting=download_setting,
                                                      fuzzy_match=0,
                                                      desc=media_info.overview,
                                                      note=self.gen_rss_note(media_info),
                                                      keyword=keyword)
                if code is False or code is None:
                    code = -1
        else:
            # 模糊匹配
            media_info = MetaInfo(title=name, mtype=mtype)
            media_info.title = name
            media_info.type = mtype
            if season:
                media_info.begin_season = int(season)
            if mtype == MediaType.MOVIE:
                if rssid:
                    # 编辑订阅：先校验是否与其它订阅冲突
                    if self.dbhelper.is_exists_rss_movie_except_rssid(title=media_info.title,
                                                                      year=media_info.year,
                                                                      rssid=rssid):
                        return 9, "订阅已存在", media_info
                    self.delete_subscribe(mtype=MediaType.MOVIE, rssid=rssid)
                code = self.dbhelper.insert_rss_movie(media_info=media_info,
                                                      state="R",
                                                      rss_sites=rss_sites,
                                                      search_sites=search_sites,
                                                      over_edition=over_edition,
                                                      filter_restype=filter_restype,
                                                      filter_pix=filter_pix,
                                                      filter_team=filter_team,
                                                      filter_rule=filter_rule,
                                                      filter_include=filter_include,
                                                      filter_exclude=filter_exclude,
                                                      save_path=save_path,
                                                      download_setting=download_setting,
                                                      fuzzy_match=1,
                                                      keyword=keyword)
                if code is False or code is None:
                    code = -1
            else:
                if rssid:
                    # 编辑订阅：先校验是否与其它订阅冲突
                    season_str = media_info.get_season_string()
                    if self.dbhelper.is_exists_rss_tv_except_rssid(title=media_info.title,
                                                                   year=media_info.year,
                                                                   season=season_str,
                                                                   rssid=rssid):
                        return 9, "订阅已存在", media_info
                    self.delete_subscribe(mtype=MediaType.TV, rssid=rssid)
                code = self.dbhelper.insert_rss_tv(media_info=media_info,
                                                   total=0,
                                                   lack=0,
                                                   state="R",
                                                   rss_sites=rss_sites,
                                                   search_sites=search_sites,
                                                   over_edition=over_edition,
                                                   filter_restype=filter_restype,
                                                   filter_pix=filter_pix,
                                                   filter_team=filter_team,
                                                   filter_rule=filter_rule,
                                                   filter_include=filter_include,
                                                   filter_exclude=filter_exclude,
                                                   save_path=save_path,
                                                   download_setting=download_setting,
                                                   fuzzy_match=1,
                                                   keyword=keyword)
                if code is False or code is None:
                    code = -1

        if code == 0:
            # 解发事件
            self.eventmanager.send_event(EventType.SubscribeAdd, {
                "media": media_info.to_dict(),
                "rssid": rssid,
                "rss_sites": rss_sites,
                "search_sites": search_sites,
                "over_edition": over_edition,
                "filter_restype": filter_restype,
                "filter_pix": filter_pix,
                "filter_team": filter_team,
                "filter_rule": filter_rule,
                "save_path": save_path,
                "download_setting": download_setting,
                "total_ep": total_ep,
                "current_ep": current_ep,
                "fuzzy_match": fuzzy_match,
                "keyword": keyword
            })
            # 发送订阅成功消息
            if in_from:
                media_info.user_name = user_name
                self.message.send_rss_success_message(in_from=in_from,
                                                      media_info=media_info)
            return code, "添加订阅成功", media_info
        elif code == 9:
            return code, "订阅已存在", media_info
        else:
            return code, "添加订阅失败", media_info

    def finish_rss_subscribe(self, rssid, media):
        """
        完成订阅
        :param rssid: 订阅ID
        :param media: 识别的媒体信息，发送消息使用
        """
        if not rssid or not media:
            return
        # 电影订阅
        rtype = "MOV" if media.type == MediaType.MOVIE else "TV"
        history_flag = False
        if media.type == MediaType.MOVIE:
            # 查询电影RSS数据
            rss = self.dbhelper.get_rss_movies(rssid=rssid)
            if not rss:
                return
            # 登记订阅历史
            history_flag = self.dbhelper.insert_rss_history(rssid=rssid,
                                                            rtype=rtype,
                                                            name=rss[0].NAME,
                                                            year=rss[0].YEAR,
                                                            tmdbid=rss[0].TMDBID,
                                                            image=media.get_poster_image(),
                                                            desc=media.overview)

            # 历史登记成功才删除订阅，防止订阅丢失
            if history_flag:
                self.delete_subscribe(mtype=MediaType.MOVIE, rssid=rssid)

        # 电视剧订阅
        else:
            # 查询电视剧RSS数据
            rss = self.dbhelper.get_rss_tvs(rssid=rssid)
            if not rss:
                return
            total = rss[0].TOTAL_EP
            # 登记订阅历史
            history_flag = self.dbhelper.insert_rss_history(rssid=rssid,
                                                            rtype=rtype,
                                                            name=rss[0].NAME,
                                                            year=rss[0].YEAR,
                                                            season=rss[0].SEASON,
                                                            tmdbid=rss[0].TMDBID,
                                                            image=media.get_poster_image(),
                                                            desc=media.overview,
                                                            total=total,
                                                            start=rss[0].CURRENT_EP)
            # 历史登记成功才删除订阅，防止订阅丢失
            if history_flag:
                self.delete_subscribe(mtype=MediaType.TV, rssid=rssid)

        if not history_flag:
            log.warn("【Rss】%s %s 订阅完成但历史登记失败，保留订阅待下次处理" % (
                media.get_title_string(),
                media.get_season_string()
            ))
            return

        # 解发事件
        self.eventmanager.send_event(EventType.SubscribeFinished, {
            "media_info": media.to_dict(),
            "rssid": rssid
        })

        # 发送订阅完成的消息
        log.info("【Rss】%s %s %s 订阅完成，删除订阅..." % (
            media.type.value,
            media.get_title_string(),
            media.get_season_string()
        ))
        self.message.send_rss_finished_message(media_info=media)

    def get_subscribe_movies(self, rid=None, state=None):
        """
        获取电影订阅
        """
        ret_dict = {}
        rss_movies = self.dbhelper.get_rss_movies(rssid=rid, state=state)
        rss_sites_valid = self.sites.get_site_names(rss=True)
        search_sites_valid = self.indexer.get_user_indexer_names()
        for rss_movie in rss_movies:
            desc = rss_movie.DESC
            note = rss_movie.NOTE
            tmdbid = rss_movie.TMDBID
            rss_sites = json.loads(rss_movie.RSS_SITES) if rss_movie.RSS_SITES else []
            search_sites = json.loads(rss_movie.SEARCH_SITES) if rss_movie.SEARCH_SITES else []
            over_edition = True if rss_movie.OVER_EDITION == 1 else False
            filter_restype = rss_movie.FILTER_RESTYPE
            filter_pix = rss_movie.FILTER_PIX
            filter_team = rss_movie.FILTER_TEAM
            filter_rule = rss_movie.FILTER_RULE
            filter_include = rss_movie.FILTER_INCLUDE
            filter_exclude = rss_movie.FILTER_EXCLUDE
            download_setting = rss_movie.DOWNLOAD_SETTING
            save_path = rss_movie.SAVE_PATH
            fuzzy_match = True if rss_movie.FUZZY_MATCH == 1 else False
            keyword = rss_movie.KEYWORD
            # 兼容旧配置
            if desc and desc.find('{') != -1:
                desc = self.__parse_rss_desc(desc)
                rss_sites = desc.get("rss_sites")
                search_sites = desc.get("search_sites")
                over_edition = True if desc.get("over_edition") == 'Y' else False
                filter_restype = desc.get("restype")
                filter_pix = desc.get("pix")
                filter_team = desc.get("team")
                filter_rule = desc.get("rule")
                download_setting = ""
                save_path = ""
                fuzzy_match = False if tmdbid else True
            if note:
                note_info = self.__parse_rss_desc(note)
            else:
                note_info = {}
            rss_sites = [site for site in rss_sites if site in rss_sites_valid]
            search_sites = [site for site in search_sites if site in search_sites_valid]
            ret_dict[str(rss_movie.ID)] = {
                "id": rss_movie.ID,
                "name": rss_movie.NAME,
                "year": rss_movie.YEAR,
                "tmdbid": rss_movie.TMDBID,
                "image": rss_movie.IMAGE,
                "overview": rss_movie.DESC,
                "rss_sites": rss_sites,
                "search_sites": search_sites,
                "over_edition": over_edition,
                "filter_restype": filter_restype,
                "filter_pix": filter_pix,
                "filter_team": filter_team,
                "filter_rule": filter_rule,
                "filter_include": filter_include,
                "filter_exclude": filter_exclude,
                "save_path": save_path,
                "download_setting": download_setting,
                "fuzzy_match": fuzzy_match,
                "state": rss_movie.STATE,
                "poster": note_info.get("poster"),
                "release_date": note_info.get("release_date"),
                "vote": note_info.get("vote"),
                "keyword": keyword

            }
        return ret_dict

    def get_subscribe_tvs(self, rid=None, state=None):
        ret_dict = {}
        rss_tvs = self.dbhelper.get_rss_tvs(rssid=rid, state=state)
        rss_sites_valid = self.sites.get_site_names(rss=True)
        search_sites_valid = self.indexer.get_user_indexer_names()
        for rss_tv in rss_tvs:
            desc = rss_tv.DESC
            note = rss_tv.NOTE
            tmdbid = rss_tv.TMDBID
            rss_sites = json.loads(rss_tv.RSS_SITES) if rss_tv.RSS_SITES else []
            search_sites = json.loads(rss_tv.SEARCH_SITES) if rss_tv.SEARCH_SITES else []
            over_edition = True if rss_tv.OVER_EDITION == 1 else False
            filter_restype = rss_tv.FILTER_RESTYPE
            filter_pix = rss_tv.FILTER_PIX
            filter_team = rss_tv.FILTER_TEAM
            filter_rule = rss_tv.FILTER_RULE
            filter_include = rss_tv.FILTER_INCLUDE
            filter_exclude = rss_tv.FILTER_EXCLUDE
            download_setting = rss_tv.DOWNLOAD_SETTING
            save_path = rss_tv.SAVE_PATH
            total_ep = rss_tv.TOTAL_EP
            current_ep = rss_tv.CURRENT_EP
            fuzzy_match = True if rss_tv.FUZZY_MATCH == 1 else False
            keyword = rss_tv.KEYWORD
            # 兼容旧配置
            if desc and desc.find('{') != -1:
                desc = self.__parse_rss_desc(desc)
                rss_sites = desc.get("rss_sites")
                search_sites = desc.get("search_sites")
                over_edition = True if desc.get("over_edition") == 'Y' else False
                filter_restype = desc.get("restype")
                filter_pix = desc.get("pix")
                filter_team = desc.get("team")
                filter_rule = desc.get("rule")
                filter_include = desc.get("include")
                filter_exclude = desc.get("exclude")
                save_path = ""
                download_setting = ""
                total_ep = desc.get("total")
                current_ep = desc.get("current")
                fuzzy_match = False if tmdbid else True
            if note:
                note_info = self.__parse_rss_desc(note)
            else:
                note_info = {}
            rss_sites = [site for site in rss_sites if site in rss_sites_valid]
            search_sites = [site for site in search_sites if site in search_sites_valid]
            ret_dict[str(rss_tv.ID)] = {
                "id": rss_tv.ID,
                "name": rss_tv.NAME,
                "year": rss_tv.YEAR,
                "season": rss_tv.SEASON,
                "tmdbid": rss_tv.TMDBID,
                "image": rss_tv.IMAGE,
                "overview": rss_tv.DESC,
                "rss_sites": rss_sites,
                "search_sites": search_sites,
                "over_edition": over_edition,
                "filter_restype": filter_restype,
                "filter_pix": filter_pix,
                "filter_team": filter_team,
                "filter_rule": filter_rule,
                "filter_include": filter_include,
                "filter_exclude": filter_exclude,
                "save_path": save_path,
                "download_setting": download_setting,
                "total": rss_tv.TOTAL,
                "lack": rss_tv.LACK,
                "downloaded": self.dbhelper.get_rss_tv_downloaded(rss_tv.ID),
                "total_ep": total_ep,
                "current_ep": current_ep,
                "fuzzy_match": fuzzy_match,
                "state": rss_tv.STATE,
                "poster": note_info.get("poster"),
                "release_date": note_info.get("release_date"),
                "vote": note_info.get("vote"),
                "keyword": keyword
            }
        return ret_dict

    @staticmethod
    def __parse_rss_desc(desc):
        """
        解析订阅的JSON字段
        """
        if not desc:
            return {}
        return json.loads(desc) or {}

    @staticmethod
    def gen_rss_note(media):
        """
        生成订阅的JSON备注信息
        :param media: 媒体信息
        :return: 备注信息
        """
        if not media:
            return {}
        note = {
            "poster": media.get_poster_image(),
            "release_date": media.release_date,
            "vote": media.vote_average
        }
        return json.dumps(note)

    def refresh_rss_metainfo(self):
        """
        定时将豆瓣订阅转换为TMDB的订阅，并更新订阅的TMDB信息
        同时结合Bangumi对动漫订阅的总集数进行交叉验证，并安全修正缺失集数
        """
        # 防止与rssdownload/subscribe_search并发写订阅数据产生交叉
        with lock:
            self.__refresh_rss_metainfo_unlocked()

    def __refresh_rss_metainfo_unlocked(self):
        """
        刷新订阅TMDB信息（需持有lock调用）
        """
        log.info("【Subscribe】开始刷新订阅TMDB信息...")
        name_follow_tmdb_changed = True
        media = Config().get_config('media')
        if media:
            name_follow_tmdb_changed = media.get("name_follow_tmdb_changed", True) or True
        rss_movies = self.get_subscribe_movies(state='R')
        for rid, rss_info in rss_movies.items():
            # 跳过模糊匹配的
            if rss_info.get("fuzzy_match"):
                continue
            rssid = rss_info.get("id")
            name = rss_info.get("name")
            year = rss_info.get("year") or ""
            tmdbid = rss_info.get("tmdbid")
            # 更新TMDB信息
            media_info = self.__get_media_info(tmdbid=tmdbid,
                                               name=name,
                                               year=year,
                                               mtype=MediaType.MOVIE,
                                               cache=False)
            if media_info and media_info.tmdb_id and media_info.title != name and name_follow_tmdb_changed:
                log.info(f"【Subscribe】检测到TMDB信息变化，更新电影订阅 {name} 为 {media_info.title}")
                # 更新订阅信息
                self.dbhelper.update_rss_movie_tmdb(rid=rssid,
                                                    tmdbid=media_info.tmdb_id,
                                                    title=media_info.title,
                                                    year=media_info.year,
                                                    image=media_info.get_message_image(),
                                                    desc=media_info.overview,
                                                    note=self.gen_rss_note(media_info))
                # 清除TMDB缓存
                self.metahelper.delete_meta_data_by_tmdbid(media_info.tmdb_id)

        # 更新电视剧
        rss_tvs = self.get_subscribe_tvs(state='R')
        for rid, rss_info in rss_tvs.items():
            # 跳过模糊匹配的
            if rss_info.get("fuzzy_match"):
                continue
            rssid = rss_info.get("id")
            name = rss_info.get("name")
            year = rss_info.get("year") or ""
            tmdbid = rss_info.get("tmdbid")
            season = rss_info.get("season") or 1
            total = rss_info.get("total") or 0
            total_ep = rss_info.get("total_ep")
            lack = rss_info.get("lack") or 0
            # 更新TMDB信息
            media_info = self.__get_media_info(tmdbid=tmdbid,
                                               name=name,
                                               year=year,
                                               mtype=MediaType.TV,
                                               cache=False)
            if not (media_info and media_info.tmdb_id):
                continue
            # 获取TMDB总集数
            total_episode = self.media.get_tmdb_season_episodes_num(
                tv_info=media_info.tmdb_info,
                season=int(str(season).replace("S", "")) if season else None) or 0
            # 用户设置了自定义总集数时，以自定义为准
            if total_ep:
                total_episode = int(total_ep)
            elif media_info.type == MediaType.ANIME or self.__is_anime_media(media_info):
                # 动漫订阅结合Bangumi交叉验证总集数
                bangumi_total, bangumi_score = self.media.get_bangumi_total_episodes(name=name,
                                                                                     year=year or None)
                if bangumi_total > 0 and bangumi_total != total_episode:
                    if not total_episode:
                        log.info(
                            f"【Subscribe】{name} TMDB未查询到第{season}季集数，使用Bangumi集数：{bangumi_total}")
                        total_episode = bangumi_total
                    elif bangumi_total > total_episode and bangumi_score >= 100:
                        # Bangumi精确命中且集数更多时采纳，
                        # 防止TMDB集数偏少（拆分季合并等）导致订阅提前完成
                        log.warn(
                            f"【Subscribe】{name} 总集数交叉验证：TMDB={total_episode}，"
                            f"Bangumi精确匹配={bangumi_total}，采纳Bangumi集数")
                        total_episode = bangumi_total
                    else:
                        # 两个情报源不一致时以TMDB为准并记录日志，等待后续刷新验证修正
                        log.info(
                            f"【Subscribe】{name} 总集数交叉验证：TMDB={total_episode}，"
                            f"Bangumi={bangumi_total}（匹配分值{bangumi_score}），以TMDB为准")
            if not total_episode:
                continue
            # 名称跟随TMDB设置
            update_name = name_follow_tmdb_changed and name != media_info.title
            # 基于缺失明细安全重算缺失集数：
            # 已下载的集不会丢失，总集数增大时自动补充新集，缩小时收敛到有效范围
            old_missing = self.dbhelper.get_rss_tv_episodes(rssid)
            # 集数变化或缺失明细存在超出总集数等异常数据时需要更新订阅集数
            update_episodes = total != total_episode \
                or (old_missing is not None and any(not (1 <= e <= total_episode) for e in old_missing))
            if not update_name and not update_episodes:
                continue
            if old_missing is None:
                # 无缺失明细，按 订阅总集数-缺失集数 估算已下载（前N集）
                have_count = max(total - lack, 0) if total else 0
                downloaded = set(range(1, have_count + 1))
            else:
                downloaded = set(range(1, total + 1)) - set(old_missing)
                if total and len(downloaded) + len(set(old_missing)) != total:
                    # 旧数据不一致时以缺失明细为准（明细外的都视为已下载处理，避免重复下载）
                    log.warn(f"【Subscribe】{name} 订阅集数数据不一致：TOTAL={total}，LACK={lack}，"
                             f"缺失明细={len(old_missing)}集，以缺失明细为准修正")
                    downloaded = set(range(1, max(total, max(old_missing or [0]) + 1))) - set(old_missing)
            new_missing = sorted(e for e in set(range(1, total_episode + 1)) - downloaded)
            lack_episode = len(new_missing)
            if update_name:
                log.info(
                    f"【Subscribe】检测到TMDB信息变化，更新电视剧订阅 {name} 为 {media_info.title}，总集数为：{total_episode}")
            elif update_episodes:
                log.info(
                    f"【Subscribe】更新电视剧订阅 {name} 总集数为：{total_episode}，缺失集数为：{lack_episode}")
            # 更新订阅信息（原子的同时更新名称、总集数、缺失集数及缺失明细）
            self.dbhelper.update_rss_tv_tmdb_v2(rid=rssid,
                                                title=media_info.title if update_name else name,
                                                year=media_info.year if update_name else year,
                                                total=total_episode,
                                                lack=lack_episode,
                                                episodes=new_missing,
                                                image=media_info.get_message_image() if update_name else None,
                                                desc=media_info.overview if update_name else None,
                                                note=self.gen_rss_note(media_info) if update_name else None,
                                                tmdbid=media_info.tmdb_id if update_name else None)
            if update_name:
                # 清除TMDB缓存
                self.metahelper.delete_meta_data_by_tmdbid(media_info.tmdb_id)
        log.info("【Subscribe】订阅TMDB信息刷新完成")

    @staticmethod
    def __is_anime_media(media_info):
        """
        判断媒体信息是否为动漫（基于TMDB类型或genre）
        """
        if not media_info:
            return False
        if media_info.type == MediaType.ANIME:
            return True
        if media_info.tmdb_info:
            genre_ids = media_info.tmdb_info.get("genre_ids") or []
            if not genre_ids:
                genres = media_info.tmdb_info.get("genres") or []
                genre_ids = [g.get("id") for g in genres if g.get("id")]
            return any(str(g) in ("16",) for g in genre_ids)
        return False

    def __get_media_info(self, tmdbid, name, year, mtype, cache=True):
        """
        综合返回媒体信息
        """
        if tmdbid and not str(tmdbid).startswith("DB:"):
            media_info = MetaInfo(title="%s %s".strip() % (name, year))
            tmdb_info = self.media.get_tmdb_info(mtype=mtype, tmdbid=tmdbid)
            media_info.set_tmdb_info(tmdb_info)
        else:
            media_info = self.media.get_media_info(title="%s %s" % (name, year), mtype=mtype, strict=True, cache=cache)
        return media_info

    def subscribe_search_all(self):
        """
        搜索R状态的所有订阅，由定时服务调用
        """
        self.subscribe_search(state="R")

    def subscribe_search(self, state="D"):
        """
        RSS订阅队列中状态的任务处理，先进行存量资源搜索，缺失的才标志为RSS状态，由定时服务调用
        """
        try:
            lock.acquire()
            # 处理电影
            self.subscribe_search_movie(state=state)
            # 处理电视剧
            self.subscribe_search_tv(state=state)
        finally:
            lock.release()

    def subscribe_search_movie(self, rssid=None, state='D'):
        """
        搜索电影RSS
        :param rssid: 订阅ID，未输入时搜索所有状态为D的，输入时搜索该ID任何状态的
        :param state: 搜索的状态，默认为队列中才搜索
        """
        if rssid:
            rss_movies = self.get_subscribe_movies(rid=rssid)
        else:
            rss_movies = self.get_subscribe_movies(state=state)
        if rss_movies:
            log.info("【Subscribe】共有 %s 个电影订阅需要搜索" % len(rss_movies))
        for rid, rss_info in rss_movies.items():
            # 跳过模糊匹配的
            if rss_info.get("fuzzy_match"):
                continue
            # 搜索站点范围
            rssid = rss_info.get("id")
            name = rss_info.get("name")
            year = rss_info.get("year") or ""
            tmdbid = rss_info.get("tmdbid")
            over_edition = rss_info.get("over_edition")
            keyword = rss_info.get("keyword")

            # 开始搜索
            self.dbhelper.update_rss_movie_state(rssid=rssid, state='S')

            try:
                # 识别
                media_info = self.__get_media_info(tmdbid, name, year, MediaType.MOVIE)
                # 未识别到媒体信息
                if not media_info or not media_info.tmdb_info:
                    self.dbhelper.update_rss_movie_state(rssid=rssid, state='R')
                    continue
                media_info.set_download_info(download_setting=rss_info.get("download_setting"),
                                             save_path=rss_info.get("save_path"))
                # 自定义搜索词
                media_info.keyword = keyword
                # 非洗版的情况检查是否存在
                if not over_edition:
                    # 检查是否存在
                    exist_flag, no_exists, _ = self.downloader.check_exists_medias(meta_info=media_info)
                    # 已经存在
                    if exist_flag:
                        log.info("【Subscribe】电影 %s 已存在" % media_info.get_title_string())
                        self.finish_rss_subscribe(rssid=rssid, media=media_info)
                        continue
                else:
                    # 洗版时按缺失来下载
                    no_exists = {}
                    # 把洗版标志加入搜索
                    media_info.over_edition = over_edition
                    # 将当前的优先级传入搜索
                    media_info.res_order = self.dbhelper.get_rss_overedition_order(rtype=media_info.type,
                                                                                   rssid=rssid)
                # 开始搜索
                filter_dict = {
                    "restype": rss_info.get('filter_restype'),
                    "pix": rss_info.get('filter_pix'),
                    "team": rss_info.get('filter_team'),
                    "rule": rss_info.get('filter_rule'),
                    "include": rss_info.get('filter_include'),
                    "exclude": rss_info.get('filter_exclude'),
                    "site": rss_info.get("search_sites")
                }
                search_result, _, _, _ = self.searcher.search_one_media(
                    media_info=media_info,
                    in_from=SearchType.RSS,
                    no_exists=no_exists,
                    sites=rss_info.get("search_sites"),
                    filters=filter_dict)
                if search_result:
                    # 洗版
                    if over_edition:
                        self.update_subscribe_over_edition(rtype=search_result.type,
                                                           rssid=rssid,
                                                           media=search_result)
                    else:
                        self.finish_rss_subscribe(rssid=rssid, media=media_info)
                else:
                    self.dbhelper.update_rss_movie_state(rssid=rssid, state='R')
            except Exception as err:
                self.dbhelper.update_rss_movie_state(rssid=rssid, state='R')
                log.error(f"【Subscribe】电影 {name} 订阅搜索失败：{str(err)}")
                continue

    def subscribe_search_tv(self, rssid=None, state="D"):
        """
        搜索电视剧RSS
        :param rssid: 订阅ID，未输入时搜索所有状态为D的，输入时检索该ID任何状态的
        :param state: 检索的状态，默认为队列中才检索
        """
        if rssid:
            rss_tvs = self.get_subscribe_tvs(rid=rssid)
        else:
            rss_tvs = self.get_subscribe_tvs(state=state)
        if rss_tvs:
            log.info("【Subscribe】共有 %s 个电视剧订阅需要检索" % len(rss_tvs))
        rss_no_exists = {}
        for rid, rss_info in rss_tvs.items():
            # 跳过模糊匹配的
            if rss_info.get("fuzzy_match"):
                continue
            rssid = rss_info.get("id")
            name = rss_info.get("name")
            year = rss_info.get("year") or ""
            tmdbid = rss_info.get("tmdbid")
            over_edition = rss_info.get("over_edition")
            keyword = rss_info.get("keyword")

            # 开始搜索
            self.dbhelper.update_rss_tv_state(rssid=rssid, state='S')

            try:
                # 识别
                media_info = self.__get_media_info(tmdbid, name, year, MediaType.TV)
                # 未识别到媒体信息
                if not media_info or not media_info.tmdb_info:
                    self.dbhelper.update_rss_tv_state(rssid=rssid, state='R')
                    continue
                # 取下载设置
                media_info.set_download_info(download_setting=rss_info.get("download_setting"),
                                             save_path=rss_info.get("save_path"))
                # 从登记薄中获取缺失剧集
                season = 1
                if rss_info.get("season"):
                    season = int(str(rss_info.get("season")).replace("S", ""))
                # 订阅季
                media_info.begin_season = season
                # 订阅ID
                media_info.rssid = rssid
                # 自定义集数
                total_ep = rss_info.get("total")
                current_ep = rss_info.get("current_ep")
                # 自定义搜索词
                media_info.keyword = keyword
                # 使用TMDB当前的总集数校正订阅总集数，避免订阅建立后TMDB集数变化导致判断失误
                fresh_total = self.media.get_tmdb_season_episodes_num(tv_info=media_info.tmdb_info,
                                                                      season=season)
                if fresh_total:
                    total_ep = fresh_total
                # 表中记录的剩余订阅集数
                episodes = self.get_subscribe_tv_episodes(rss_info.get("id"))
                if episodes is None:
                    episodes = []
                    if current_ep:
                        episodes = list(range(current_ep, (total_ep or current_ep) + 1))
                if total_ep and episodes:
                    # 缺失明细超出总集数的异常数据修复
                    episodes = [ep for ep in episodes if ep <= int(total_ep)]
                rss_no_exists[media_info.tmdb_id] = [
                    {
                        "season": season,
                        "episodes": episodes,
                        "total_episodes": total_ep
                    }
                ]
                # 非洗版时检查本地媒体库情况
                if not over_edition:
                    exist_flag, library_no_exists, _ = self.downloader.check_exists_medias(
                        meta_info=media_info,
                        total_ep={season: total_ep} if total_ep else None)
                    # 当前剧集已存在，跳过
                    if exist_flag:
                        # 已全部存在
                        if not library_no_exists \
                                or not library_no_exists.get(media_info.tmdb_id):
                            log.info("【Subscribe】电视剧 %s 订阅剧集已全部存在" % (
                                media_info.get_title_string()))
                            # 完成订阅
                            self.finish_rss_subscribe(rssid=rss_info.get("id"),
                                                      media=media_info)
                        continue
                    # 只追新不补旧：媒体库中缺失且比已处理进度更新、最近播出的集才下载
                    download_episodes = self.get_subscribe_download_episodes(
                        tmdbid=media_info.tmdb_id,
                        season=season,
                        library_no_exists=library_no_exists,
                        total_ep=total_ep,
                        current_ep=current_ep,
                        title=media_info.title or name,
                        rssid=rssid)
                    if not download_episodes:
                        log.info("【Subscribe】%s 媒体库中缺失的集均已看过（只追新不补旧），跳过搜索" % (
                            media_info.get_title_string()))
                        self.dbhelper.update_rss_tv_state(rssid=rssid, state='R')
                        if self.__get_lack_episodes(rssid) is not None:
                            self.update_subscribe_tv_lack(rssid=rssid,
                                                          media_info=media_info,
                                                          seasoninfo=[{"season": media_info.get_season_seq()}])
                        continue
                    rss_no_exists[media_info.tmdb_id] = [
                        {
                            "season": season,
                            "episodes": download_episodes,
                            "total_episodes": total_ep
                        }
                    ]
                    log.info("【Subscribe】%s 订阅待下载季集：%s" % (
                        media_info.get_title_string(),
                        rss_no_exists.get(media_info.tmdb_id)
                    ))
                else:
                    # 把洗版标志加入检索
                    media_info.over_edition = over_edition
                    # 将当前的优先级传入检索
                    media_info.res_order = self.dbhelper.get_rss_overedition_order(rtype=MediaType.TV,
                                                                                   rssid=rssid)
                # 开始检索
                filter_dict = {
                    "restype": rss_info.get('filter_restype'),
                    "pix": rss_info.get('filter_pix'),
                    "team": rss_info.get('filter_team'),
                    "rule": rss_info.get('filter_rule'),
                    "include": rss_info.get('filter_include'),
                    "exclude": rss_info.get('filter_exclude'),
                    "site": rss_info.get("search_sites")
                }
                search_result, no_exists, _, _ = self.searcher.search_one_media(
                    media_info=media_info,
                    in_from=SearchType.RSS,
                    no_exists=rss_no_exists,
                    sites=rss_info.get("search_sites"),
                    filters=filter_dict)
                if search_result:
                    # 只有真实下载齐全后才完成订阅，避免误删订阅
                    # 洗版
                    if over_edition:
                        self.update_subscribe_over_edition(rtype=media_info.type,
                                                           rssid=rssid,
                                                           media=search_result)
                    elif not self.__get_lack_episodes(rssid):
                        # 所有集都已处理完（含已播出），才能完成订阅
                        self.finish_rss_subscribe(rssid=rssid, media=media_info)
                    else:
                        # 连载中：只下载了其中几集，保持"正在订阅"并刷新缺失集数
                        self.update_subscribe_tv_lack(rssid=rssid,
                                                      media_info=media_info,
                                                      seasoninfo=[{"season": media_info.get_season_seq()}])
                elif no_exists and no_exists.get(media_info.tmdb_id):
                    # 更新状态
                    self.update_subscribe_tv_lack(rssid=rssid,
                                                  media_info=media_info,
                                                  seasoninfo=no_exists.get(media_info.tmdb_id))
                else:
                    # 未搜索到资源或缺失信息为空，订阅保持R状态继续等待，不做完成处理
                    log.info("【Subscribe】电视剧 %s 未搜索到资源，保持订阅状态" % media_info.get_title_string())
                    self.dbhelper.update_rss_tv_state(rssid=rssid, state='R')
                    # 不管本轮有没有搜到资源，都按"尚未处理到的集"刷新缺失集数，
                    # 否则界面的"已下载 x/总集数"会一直停留在旧值
                    if self.__get_lack_episodes(rssid):
                        self.update_subscribe_tv_lack(rssid=rssid,
                                                      media_info=media_info,
                                                      seasoninfo=[{"season": media_info.get_season_seq()}])
            except Exception as err:
                log.error(f"【Subscribe】电视剧 {name} 订阅搜索失败：{str(err)}")
                self.dbhelper.update_rss_tv_state(rssid=rssid, state='R')
                continue

    def update_rss_state(self, rtype, rssid, state):
        """
        根据类型更新订阅状态
        :param rtype: 订阅类型
        :param rssid: 订阅ID
        :param state: 状态 R/D/S
        """
        if rtype == MediaType.MOVIE:
            self.dbhelper.update_rss_movie_state(rssid=rssid, state=state)
        else:
            self.dbhelper.update_rss_tv_state(rssid=rssid, state=state)

    def update_subscribe_over_edition(self, rtype, rssid, media):
        """
        更新洗版订阅
        :param rtype: 订阅类型
        :param rssid: 订阅ID
        :param media: 含订阅信息的媒体信息
        :return 完成订阅返回True，否则返回False
        """
        if not rssid \
                or not media.res_order \
                or not media.filter_rule \
                or not media.res_order:
            return False
        # 更新订阅命中的优先级
        self.dbhelper.update_rss_filter_order(rtype=media.type,
                                              rssid=rssid,
                                              res_order=media.res_order)
        # 检查是否匹配最高优先级规则
        over_edition_order = self.filter.get_rule_first_order(rulegroup=media.filter_rule)
        if int(media.res_order) >= int(over_edition_order):
            # 完成洗版订阅
            self.finish_rss_subscribe(rssid=rssid, media=media)
            return True
        else:
            self.update_rss_state(rtype=rtype, rssid=rssid, state='R')
        return False

    def check_subscribe_over_edition(self, rtype, rssid, res_order):
        """
        检查洗版订阅的优先级
        :param rtype: 订阅类型
        :param rssid: 订阅ID
        :param res_order: 优先级
        :return 资源更优先返回True，否则返回False
        """
        pre_res_order = self.dbhelper.get_rss_overedition_order(rtype=rtype, rssid=rssid)
        if not pre_res_order:
            return True
        return True if int(pre_res_order) < int(res_order) else False

    def __get_downloaded_count(self, rssid=None):
        progress_map = getattr(self, "_subscribe_progress", None) or {}
        if rssid and int(rssid) in progress_map:
            return progress_map[int(rssid)].get("downloaded")
        return getattr(self, "_downloaded_count", None)

    def __get_lack_episodes(self, rssid=None):
        progress_map = getattr(self, "_subscribe_progress", None) or {}
        if rssid and int(rssid) in progress_map:
            return progress_map[int(rssid)].get("lack")
        return getattr(self, "_lack_episodes", None)

    def update_subscribe_tv_lack(self, rssid, media_info, seasoninfo):
        """
        更新电视剧订阅缺失集数
        """
        if not seasoninfo:
            return
        self.dbhelper.update_rss_tv_state(rssid=rssid, state='R')
        self.dbhelper.update_rss_tv_downloaded(rssid=rssid, count=self.__get_downloaded_count(rssid))
        lack_episodes = self.__get_lack_episodes(rssid)
        if lack_episodes:
            log.info("【Subscribe】更新电视剧 %s %s 缺失集数为 %s" % (
                media_info.get_title_string(), media_info.get_season_string(), len(lack_episodes)))
            self.dbhelper.update_rss_tv_lack(rssid=rssid, lack_episodes=lack_episodes)
            return
        for info in seasoninfo:
            if str(info.get("season")) == media_info.get_season_seq():
                if info.get("episodes"):
                    episodes = sorted(set(int(ep) for ep in info.get("episodes") if str(ep).isdigit()))
                    # 总集数内的合法集数才登记，防止异常集数导致订阅永久卡死
                    total = 0
                    try:
                        rss = self.dbhelper.get_rss_tvs(rssid=rssid)
                        if rss:
                            total = int(rss[0].TOTAL or 0)
                    except Exception as err:
                        ExceptionUtils.exception_traceback(err)
                    if total:
                        episodes = [ep for ep in episodes if 0 < ep <= total]
                    log.info("【Subscribe】更新电视剧 %s %s 缺失集数为 %s" % (
                        media_info.get_title_string(),
                        media_info.get_season_string(),
                        len(episodes)))
                    self.dbhelper.update_rss_tv_lack(rssid=rssid, lack_episodes=episodes)
                break

    def get_subscribe_tv_episodes(self, rssid):
        """
        查询数据库中订阅的电视剧缺失集数
        """
        return self.dbhelper.get_rss_tv_episodes(rssid)

    def get_subscribe_download_episodes(self, tmdbid, season, library_no_exists, total_ep=None, current_ep=None,
                                        title=None, rssid=None):
        """
        计算订阅本轮真正需要下载的集数：只追新、不补旧。
        很多用户看完一集就删除一集，媒体库里缺失的旧集并不代表还需要下载，因此需要：
          1、媒体库中确实缺失的集
          2、比"已处理进度"更新的集：进度取媒体库中现存的集、转移历史中出现过的集（看后删除的集也算已处理）、
             下载历史中出现过的集、订阅已持久化的进度下限（DOWNLOADED，单调不减）以及订阅设置的开始集数，
             避免把已经看过的旧集重新下载一遍
          3、只保留最近播出的集：很久以前播出的旧集不再补下（播出日期未知或未播出的按需要处理）
        :param tmdbid: TMDBID
        :param season: 季号
        :param library_no_exists: check_exists_medias返回的媒体库缺失季集信息
        :param total_ep: 该季总集数
        :param current_ep: 订阅设置的开始集数
        :param title: 媒体标题，用于按名称匹配转移历史
        :param rssid: 订阅ID，用于读取并更新订阅已处理进度下限（单调不回退）
        :return: 需要下载的集号列表
        """
        # 媒体库中缺失的集（兼容TMDBID与媒体库检查结果键的类型差异）
        keys = [tmdbid, str(tmdbid)]
        try:
            keys.append(int(tmdbid))
        except (TypeError, ValueError):
            pass
        library_items = []
        for key in keys:
            library_items = (library_no_exists or {}).get(key) or []
            if library_items:
                break
        missing = set()
        season_total = 0
        for item in library_items:
            if not item:
                continue
            try:
                item_season = int(str(item.get("season") or 1).replace("S", ""))
            except (TypeError, ValueError):
                item_season = 1
            if item_season != int(season):
                continue
            episodes = set(item.get("episodes") or [])
            # 该季的实际集数（以媒体库检查结果为准，订阅的TOTAL可能被Bangumi等放大）
            if item.get("total_episodes"):
                try:
                    season_total = max(season_total, int(item["total_episodes"]))
                except (TypeError, ValueError):
                    pass
            if item.get("all_missing") and item.get("total_episodes"):
                episodes |= set(range(1, int(item["total_episodes"]) + 1))
            missing |= episodes
        if not missing:
            return []
        if not season_total:
            season_total = max(missing)
        # 已处理进度：媒体库中已存在的集 + 转移历史中出现过的集 + 下载历史中出现过的集 + 订阅持久化的进度下限 + 订阅设置的开始集数
        known = set(range(1, season_total + 1)) - missing
        # 同一部剧在TMDB上可能存在重复条目（识别时可能落到另一个TMDBID下），转移历史/下载历史按原名/别名一并查询
        extra_titles = []
        try:
            tv_info = self.media.get_tmdb_info(mtype=MediaType.TV, tmdbid=tmdbid) or {}
            for alias in (tv_info.get("name"), tv_info.get("original_name")):
                alias = str(alias or "").strip()
                if alias and alias != title and alias not in extra_titles:
                    extra_titles.append(alias)
        except Exception as err:
            ExceptionUtils.exception_traceback(err)
        known |= set(self.dbhelper.get_transfer_history_episodes(tmdbid=tmdbid, season=season, title=title,
                                                                 extra_titles=extra_titles))
        # 只要加入过下载器的集也算已处理，避免转移历史缺失或尚未完成转存时被重复下载
        known |= set(self.dbhelper.get_download_history_episodes(tmdbid=tmdbid, season=season, title=title,
                                                                 extra_titles=extra_titles))
        if current_ep:
            try:
                known.add(int(current_ep) - 1)
            except (TypeError, ValueError):
                pass
        # 订阅表中持久化的已处理集数作为进度下限（单调不回退）：
        # 即使看后删除且转移/下载历史丢失，进度也不会回退到更早的集
        if rssid and hasattr(self.dbhelper, "get_rss_tv_downloaded"):
            try:
                recorded_progress = int(self.dbhelper.get_rss_tv_downloaded(rssid) or 0)
                if recorded_progress > 0:
                    cap = int(total_ep or season_total or recorded_progress)
                    known.add(min(recorded_progress, cap) if cap > 0 else recorded_progress)
            except (TypeError, ValueError):
                pass
        progress = max(known) if known else 0
        # 订阅界面显示"已下载 x/总集数"用的是 总集数-缺失集数，
        # 因此缺失集数应记录"尚未处理到的集"（含未播出的），而不是本轮要下载的集
        self._downloaded_count = progress
        try:
            lack_episodes = list(range(progress + 1, int(total_ep or season_total or max(missing)) + 1))
        except (TypeError, ValueError):
            lack_episodes = []
        self._lack_episodes = lack_episodes
        if rssid:
            if getattr(self, "_subscribe_progress", None) is None:
                self._subscribe_progress = {}
            try:
                self._subscribe_progress[int(rssid)] = {
                    "downloaded": progress,
                    "lack": lack_episodes
                }
            except (TypeError, ValueError):
                pass
            if progress > 0 and hasattr(self.dbhelper, "update_rss_tv_downloaded"):
                self.dbhelper.update_rss_tv_downloaded(rssid=rssid, count=progress)
        # 每集播出日期，缺失的按上一集+7天推算，避免老剧尾集无日期被当成新集
        air_dates = {}
        for episode in self.media.get_tmdb_season_episodes(tmdbid=tmdbid, season=int(season)):
            if episode.get("episode_number"):
                air_dates[int(episode["episode_number"])] = episode.get("air_date")
        last_date = None
        for episode in range(1, max(season_total, max(missing)) + 1):
            air_date = air_dates.get(episode)
            if air_date:
                last_date = air_date
            elif last_date:
                try:
                    air_dates[episode] = (datetime.datetime.strptime(str(last_date), "%Y-%m-%d")
                                          + datetime.timedelta(days=7)).strftime("%Y-%m-%d")
                except (TypeError, ValueError):
                    pass
                last_date = air_dates.get(episode) or last_date
        if not air_dates:
            # 查询TMDB季信息失败时不能把整季都当成需要下载，本轮按只追新处理
            log.warn("【Subscribe】%s 第%s季 未获取到TMDB播出日期，本轮仅追最新集" % (title or tmdbid, season))
        expire_date = (datetime.date.today() - datetime.timedelta(days=RSS_NEW_EPISODE_DAYS)).strftime("%Y-%m-%d")
        download_episodes = []
        for episode in sorted(missing):
            # 已经处理过的集（含看后删除的）不再补下
            if episode <= progress:
                continue
            air_date = air_dates.get(episode)
            # 很久以前播出的旧集不再补下
            if air_date and str(air_date) < expire_date:
                continue
            # 还没播出的集先不下载（否则会一直去搜不存在的集，界面缺失集数也会把未播集算进去）
            if air_date and str(air_date) > datetime.date.today().strftime("%Y-%m-%d"):
                continue
            download_episodes.append(episode)
        # 单轮下载数量保护：未显式设置开始集数时只取最新的若干集，
        # 避免TMDB播出日期缺失等异常情况下一次性补下整季（设置了开始集数则按用户意图处理）
        if not current_ep and len(download_episodes) > RSS_NEW_EPISODE_MAX_BATCH:
            log.warn("【Subscribe】%s 第%s季 本轮待下载集数过多（%s集），仅下载最新 %s 集：%s" % (
                title or tmdbid, season, len(download_episodes), RSS_NEW_EPISODE_MAX_BATCH,
                download_episodes[-RSS_NEW_EPISODE_MAX_BATCH:]))
            download_episodes = download_episodes[-RSS_NEW_EPISODE_MAX_BATCH:]
        return download_episodes

    def check_history(self, type_str, name, year, season):
        """
        检查订阅历史是否存在
        """
        return self.dbhelper.check_rss_history(type_str=type_str,
                                               name=name,
                                               year=year,
                                               season=season)

    def delete_subscribe(self, mtype,
                         title=None, year=None, season=None, rssid=None, tmdbid=None):
        """
        删除电影订阅
        """
        if mtype == MediaType.MOVIE:
            return self.dbhelper.delete_rss_movie(title=title, year=year, rssid=rssid, tmdbid=tmdbid)
        else:
            return self.dbhelper.delete_rss_tv(title=title, season=season, rssid=rssid, tmdbid=tmdbid)

    def get_subscribe_id(self, mtype,
                         title, year=None, season=None, tmdbid=None):
        """
        获取订阅ID
        """
        if mtype == MediaType.MOVIE:
            return self.dbhelper.get_rss_movie_id(title=title,
                                                  year=year,
                                                  tmdbid=tmdbid)
        else:
            return self.dbhelper.get_rss_tv_id(title=title,
                                               year=year,
                                               season=season,
                                               tmdbid=tmdbid)

    def truncate_rss_episodes(self):
        """
        清空订阅缺失集数
        """
        self.dbhelper.truncate_rss_episodes()
