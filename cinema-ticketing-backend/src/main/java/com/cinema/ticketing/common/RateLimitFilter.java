package com.cinema.ticketing.common;

import com.cinema.ticketing.service.RateLimitService;
import com.fasterxml.jackson.databind.ObjectMapper;
import jakarta.servlet.FilterChain;
import jakarta.servlet.ServletException;
import jakarta.servlet.http.HttpServletRequest;
import jakarta.servlet.http.HttpServletResponse;
import org.slf4j.Logger;
import org.slf4j.LoggerFactory;
import org.springframework.beans.factory.annotation.Value;
import org.springframework.http.MediaType;
import org.springframework.web.filter.OncePerRequestFilter;

import java.io.IOException;
import java.nio.charset.StandardCharsets;
import java.security.MessageDigest;
import java.util.Map;

/**
 * 注册方式见 {@link com.cinema.ticketing.config.WebFilterConfiguration}，不再用 {@code @Component} 扫描。
 */
public class RateLimitFilter extends OncePerRequestFilter {

    private static final Logger log = LoggerFactory.getLogger(RateLimitFilter.class);

    private final RateLimitService rateLimitService;
    private final ObjectMapper objectMapper;
    private final int requestLimit;
    private final String trustedProxyHeader;

    public RateLimitFilter(RateLimitService rateLimitService, ObjectMapper objectMapper,
                           @Value("${rate-limit.requests-per-minute:120}") int requestLimit,
                           @Value("${rate-limit.trusted-proxy-header:cinema-nginx}") String trustedProxyHeader) {
        this.rateLimitService = rateLimitService;
        this.objectMapper = objectMapper;
        this.requestLimit = requestLimit;
        this.trustedProxyHeader = trustedProxyHeader;
    }

    @Override
    protected boolean shouldNotFilter(HttpServletRequest request) {
        String path = request.getRequestURI();
        return !path.startsWith("/api/") || "/api/health".equals(path) || "/api/payments/alipay/notify".equals(path);
    }

    @Override
    protected void doFilterInternal(HttpServletRequest request, HttpServletResponse response,
                                    FilterChain filterChain) throws ServletException, IOException {
        String clientKey = request.getRemoteAddr();
        String proxyHeader = request.getHeader("X-Trusted-Proxy");
        if (trustedProxyHeader != null && !trustedProxyHeader.isBlank() && proxyHeader != null
                && MessageDigest.isEqual(
                        trustedProxyHeader.getBytes(StandardCharsets.UTF_8),
                        proxyHeader.getBytes(StandardCharsets.UTF_8))) {
            String realIp = request.getHeader("X-Real-IP");
            if (realIp != null && !realIp.isBlank()) {
                clientKey = realIp.trim();
            }
        }
        try {
            if (!rateLimitService.allow(clientKey, requestLimit, 60)) {
                response.setStatus(429);
                response.setContentType(MediaType.APPLICATION_JSON_VALUE);
                response.setCharacterEncoding("UTF-8");
                objectMapper.writeValue(response.getWriter(), Map.of("code", 429, "message", "请求过于频繁"));
                return;
            }
        } catch (RuntimeException exception) {
            // Redis is a protection mechanism; a Redis outage must not make the API unavailable.
            log.warn("Rate limit check degraded open for client={} path={}: {}",
                    clientKey, request.getRequestURI(), exception.getMessage());
        }
        filterChain.doFilter(request, response);
    }
}
