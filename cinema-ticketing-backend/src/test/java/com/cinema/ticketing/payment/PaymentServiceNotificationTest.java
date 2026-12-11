package com.cinema.ticketing.payment;

import com.cinema.ticketing.common.BusinessException;
import org.junit.jupiter.api.Test;
import org.mockito.ArgumentCaptor;

import java.math.BigDecimal;
import java.time.LocalDateTime;
import java.util.HashMap;
import java.util.Map;

import static org.junit.jupiter.api.Assertions.assertEquals;
import static org.junit.jupiter.api.Assertions.assertNotNull;
import static org.junit.jupiter.api.Assertions.assertThrows;
import static org.mockito.ArgumentMatchers.any;
import static org.mockito.ArgumentMatchers.eq;
import static org.mockito.Mockito.mock;
import static org.mockito.Mockito.verify;
import static org.mockito.Mockito.when;

class PaymentServiceNotificationTest {

    private PaymentStore.Payment samplePayment() {
        return new PaymentStore.Payment(
                1L, 10L, "O202610180001", 9L, "PAY-1", new BigDecimal("42.00"),
                "INIT", "UNPAID", "SANDBOX", "app-1", "seller-1", null,
                LocalDateTime.of(2026, 10, 18, 20, 0),
                LocalDateTime.of(2026, 10, 18, 21, 0),
                "SCHEDULED", null, null, null);
    }

    @Test
    void rejectsMissingOutTradeNoAndInvalidAmountAsBadRequest() {
        PaymentStore store = mock(PaymentStore.class);
        PaymentChannel channel = mock(PaymentChannel.class);
        PaymentProperties properties = new PaymentProperties();
        PaymentSeatRelease seats = mock(PaymentSeatRelease.class);
        when(channel.verify(any())).thenReturn(true);
        PaymentStore.Payment payment = samplePayment();
        when(store.find("PAY-1")).thenReturn(payment);

        PaymentService service = new PaymentService(store, channel, properties, seats);

        BusinessException missingTrade = assertThrows(BusinessException.class,
                () -> service.notification(Map.of("app_id", "app-1")));
        assertEquals(400, missingTrade.getCode());

        BusinessException badAmount = assertThrows(BusinessException.class,
                () -> service.notification(Map.of(
                        "out_trade_no", "PAY-1",
                        "app_id", "app-1",
                        "seller_id", "seller-1",
                        "total_amount", "not-a-number",
                        "trade_status", "TRADE_SUCCESS")));
        assertEquals(400, badAmount.getCode());
    }

    @Test
    void fallsBackToBeijingNowWhenGmtPaymentIsMissingOrMalformed() {
        PaymentStore store = mock(PaymentStore.class);
        PaymentChannel channel = mock(PaymentChannel.class);
        PaymentProperties properties = new PaymentProperties();
        PaymentSeatRelease seats = mock(PaymentSeatRelease.class);
        when(channel.verify(any())).thenReturn(true);
        PaymentStore.Payment payment = samplePayment();
        when(store.find("PAY-1")).thenReturn(payment);
        when(store.confirmPaid(eq("PAY-1"), any())).thenReturn(payment);

        PaymentService service = new PaymentService(store, channel, properties, seats);
        Map<String, String> params = new HashMap<>();
        params.put("out_trade_no", "PAY-1");
        params.put("app_id", "app-1");
        params.put("seller_id", "seller-1");
        params.put("total_amount", "42.00");
        params.put("trade_status", "TRADE_SUCCESS");
        params.put("trade_no", "ALI-999");
        params.put("notify_id", "NID-1");
        params.put("gmt_payment", "bad-timestamp");

        service.notification(params);

        ArgumentCaptor<PaymentChannel.Trade> tradeCaptor = ArgumentCaptor.forClass(PaymentChannel.Trade.class);
        verify(store).confirmPaid(eq("PAY-1"), tradeCaptor.capture());
        assertNotNull(tradeCaptor.getValue().paidAt());
        verify(seats).release(payment);
        verify(store).recordNotice(payment, "NID-1", "TRADE_SUCCESS");
    }
}
