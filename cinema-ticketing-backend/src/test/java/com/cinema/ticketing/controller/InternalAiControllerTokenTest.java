package com.cinema.ticketing.controller;

import com.cinema.ticketing.common.BusinessException;
import org.junit.jupiter.api.Test;
import org.springframework.jdbc.core.JdbcTemplate;

import static org.junit.jupiter.api.Assertions.assertEquals;
import static org.junit.jupiter.api.Assertions.assertThrows;
import static org.mockito.Mockito.mock;

class InternalAiControllerTokenTest {

    @Test
    void rejectsBlankConfiguredTokenAndMismatchedTokens() {
        JdbcTemplate jdbc = mock(JdbcTemplate.class);
        InternalAiController blankConfig = new InternalAiController(jdbc, "   ");
        BusinessException blankEx = assertThrows(BusinessException.class, () -> blankConfig.refundPolicy("   "));
        assertEquals(401, blankEx.getCode());

        InternalAiController controller = new InternalAiController(jdbc, "secret-token");
        BusinessException nullEx = assertThrows(BusinessException.class, () -> controller.refundPolicy(null));
        assertEquals(401, nullEx.getCode());

        BusinessException wrongEx = assertThrows(BusinessException.class, () -> controller.refundPolicy("secret-toke"));
        assertEquals(401, wrongEx.getCode());
    }
}
