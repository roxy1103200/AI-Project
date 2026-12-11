package com.cinema.ticketing.common;

import java.time.Clock;
import java.time.LocalDate;
import java.time.LocalDateTime;
import java.time.ZoneId;

/** 影院业务统一墙钟（Asia/Shanghai），避免宿主机/容器 JVM 时区差异造成 8 小时偏差。 */
public final class CinemaClock {

    public static final ZoneId BEIJING = ZoneId.of("Asia/Shanghai");

    private CinemaClock() {
    }

    public static Clock system() {
        return Clock.system(BEIJING);
    }

    public static LocalDateTime now() {
        return LocalDateTime.now(BEIJING);
    }

    public static LocalDate today() {
        return LocalDate.now(BEIJING);
    }
}
