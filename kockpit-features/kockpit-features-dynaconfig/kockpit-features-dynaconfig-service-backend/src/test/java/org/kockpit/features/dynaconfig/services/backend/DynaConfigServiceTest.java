package org.kockpit.features.dynaconfig.services.backend;

import org.junit.jupiter.api.Test;
import org.kockpit.communication.Message;
import org.kockpit.communication.Publisher;
import org.kockpit.features.dynaconfig.service.DynaConfigDto;

import java.util.ArrayList;
import java.util.List;

import static org.assertj.core.api.Assertions.assertThat;

class DynaConfigServiceTest {

    private final List<Message> published = new ArrayList<>();
    private final Publisher publisher = published::add;
    private final DynaConfigService service = new DynaConfigService(List.of(publisher));

    @Test
    void republishKeepsDomainEnvAndAppIdOfAValueSetFromTheConsole() {
        // The console sends the manifest's value only: no domain, env nor appId in the body.
        DynaConfigDto fromConsole = DynaConfigDto.builder().key("canary.pourcentage").value("10").build();

        service.update("communautes", "dev", "communaute-traitement", fromConsole);
        published.clear();
        service.republish();

        assertThat(published).singleElement().satisfies(message -> {
            assertThat(message.getDomain()).isEqualTo("communautes");
            assertThat(message.getEnv()).isEqualTo("dev");
            assertThat(message.getAppId()).isEqualTo("communaute-traitement");
            assertThat(message.getKeyValues()).singleElement()
                    .satisfies(kv -> assertThat(kv.value()).isEqualTo("10"));
        });
    }

    @Test
    void valueSetFromTheConsoleIsListedForItsApplication() {
        service.update("communautes", "dev", "communaute-traitement",
                DynaConfigDto.builder().key("canary.pourcentage").value("10").build());

        assertThat(service.get("communautes", "dev", "communaute-traitement"))
                .singleElement()
                .satisfies(dto -> assertThat(dto.getAppId()).isEqualTo("communaute-traitement"));
    }
}
