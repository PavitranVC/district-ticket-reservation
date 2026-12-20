package com.ticketreservation.sunlightalarm

import org.junit.Assert.assertEquals
import org.junit.Assert.assertFalse
import org.junit.Assert.assertNull
import org.junit.Assert.assertSame
import org.junit.Assert.assertTrue
import org.junit.Test
import java.util.concurrent.atomic.AtomicBoolean
import java.util.concurrent.atomic.AtomicLong

class ActiveStreamSlotTest {

    @Test
    fun staleWorkerCannotFlashConnectedOrStompNewerWorker() {
        val streamConnected = AtomicBoolean(false)
        val connectAttempt = AtomicLong(0L)
        val lastForceDisconnect = AtomicLong(0L)
        val lastActivity = AtomicLong(0L)
        val slot = NtfyListenerService.ActiveStreamSlot<Any, Any, Any>(
            streamConnected = streamConnected,
            connectAttemptStartedElapsedMs = connectAttempt,
            lastForceDisconnectElapsedMs = lastForceDisconnect,
            lastStreamActivityElapsedMs = lastActivity
        )

        val genA = slot.startNextGeneration(100L)
        val connA = Any()
        val readerA = Any()
        val netA = Any()
        assertTrue(slot.markConnectAttemptStarted(genA, 110L))
        assertTrue(slot.tryRegisterConnection(genA, connA, netA))

        // Stop A and immediately start worker B (still connecting, no reader yet)
        val drainedA = slot.stopAndDrain()
        assertSame(connA, drainedA.connection)
        assertNull(drainedA.reader)
        assertFalse(streamConnected.get())

        val genB = slot.startNextGeneration(200L)
        val connB = Any()
        val readerB = Any()
        val netB = Any()
        assertTrue(slot.markConnectAttemptStarted(genB, 210L))
        assertTrue(slot.tryRegisterConnection(genB, connB, netB))

        // Stale worker A must NOT mutate shared state or flash streamConnected=true
        assertFalse(slot.markConnectAttemptStarted(genA, 999L))
        assertFalse(slot.tryRegisterConnection(genA, Any(), Any()))
        assertFalse(slot.tryRegisterReader(genA, readerA, 300L))
        assertFalse(streamConnected.get())
        assertEquals(210L, connectAttempt.get())
        assertSame(connB, slot.connection)
        assertSame(netB, slot.network)
        assertNull(slot.reader)

        // Worker A finally block must NOT clobber worker B
        slot.releaseIfMatches(connA, readerA)
        assertSame(connB, slot.connection)
        assertSame(netB, slot.network)
        assertEquals(210L, connectAttempt.get())
        assertFalse(streamConnected.get())

        // Worker B registers its reader and becomes connected
        assertTrue(slot.tryRegisterReader(genB, readerB, 250L))
        assertTrue(streamConnected.get())
        assertSame(readerB, slot.reader)
        assertEquals(0L, connectAttempt.get())
        assertEquals(250L, lastActivity.get())

        // Worker A releasing again after B connected still must NOT clear B
        slot.releaseIfMatches(connA, readerA)
        assertTrue(streamConnected.get())
        assertSame(connB, slot.connection)
        assertSame(readerB, slot.reader)
        assertSame(netB, slot.network)

        // Worker B releasing cleanly clears everything
        slot.releaseIfMatches(connB, readerB)
        assertFalse(streamConnected.get())
        assertNull(slot.connection)
        assertNull(slot.reader)
        assertNull(slot.network)
    }

    @Test
    fun concurrentGenerationTransitions_neverCorruptLatestWorkerSlot() {
        val streamConnected = AtomicBoolean(false)
        val connectAttempt = AtomicLong(0L)
        val lastForceDisconnect = AtomicLong(0L)
        val lastActivity = AtomicLong(0L)
        val slot = NtfyListenerService.ActiveStreamSlot<Any, Any, Any>(
            streamConnected = streamConnected,
            connectAttemptStartedElapsedMs = connectAttempt,
            lastForceDisconnectElapsedMs = lastForceDisconnect,
            lastStreamActivityElapsedMs = lastActivity
        )

        val gens = mutableListOf<Long>()
        val conns = mutableListOf<Any>()
        repeat(20) { i ->
            slot.stopAndDrain()
            val g = slot.startNextGeneration(1_000L + i)
            val c = Any()
            assertTrue(slot.tryRegisterConnection(g, c, Any()))
            gens.add(g)
            conns.add(c)
        }

        // Only the final generation remains active and able to register a reader
        val finalGen = gens.last()
        val finalConn = conns.last()
        for (i in 0 until gens.lastIndex) {
            assertFalse(slot.isCurrentWorker(gens[i]))
            assertFalse(slot.tryRegisterReader(gens[i], Any(), 9_999L))
        }
        assertTrue(slot.isCurrentWorker(finalGen))
        val finalReader = Any()
        assertTrue(slot.tryRegisterReader(finalGen, finalReader, 2_000L))
        assertSame(finalConn, slot.connection)
        assertSame(finalReader, slot.reader)
        assertTrue(streamConnected.get())
    }
}
